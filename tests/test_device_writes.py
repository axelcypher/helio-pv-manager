"""What really reaches the devices, and what a disturbed line makes of it: the drivers talk to
the simulator over 127.0.0.1, the server in between can go silent, hang up or answer late."""

import asyncio
import struct

import pytest

import helio.modbus as modbus
from helio.devices import DRIVERS, AbbTerraAC, SmaEnergyMeter, SmaHybrid, SmaStorage, make_driver
from helio.modbus import ModbusError, set_write_guard
from helio.simulator.server import ModbusRtuOverTcpSimServer, ModbusTcpSimServer, Simulator, s32

NAN_S32, NAN_U32 = [0x8000, 0], [0xFFFF, 0xFFFF]


class Line(ModbusTcpSimServer):
    """`mode`: "ok", "silent" (takes requests, never answers) or "cut" (carries the request
    out, then the connection breaks before the answer)."""

    def __init__(self, bank):
        super().__init__(bank)
        self.mode, self.written, self.resets, self.port = "ok", [], 0, 0

    def process(self, pdu):
        if pdu[0] in (6, 16):
            register = struct.unpack(">H", pdu[1:3])[0]
            self.written.append((register, int.from_bytes(pdu[6:] if pdu[0] == 16 else pdu[3:], "big")))
        return super().process(pdu)

    async def handle(self, reader, writer):
        try:
            while True:
                tid, _, length, unit = struct.unpack(">HHHB", await reader.readexactly(7))
                pdu = await reader.readexactly(length - 1)
                if self.mode == "silent":
                    continue
                resp = self.process(pdu)
                if self.mode == "cut":
                    return
                writer.write(struct.pack(">HHHB", tid, 0, len(resp) + 1, unit) + resp)
        except ConnectionResetError:
            self.resets += 1
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()


def with_wallbox(check, line_class=Line, **conf):
    """Runs check(wallbox driver, line) with the simulated wallbox behind the line."""

    async def main():
        line = line_class(Simulator().wallbox)
        server = await asyncio.start_server(line.handle, "127.0.0.1", 0)
        line.port = server.sockets[0].getsockname()[1]
        wb = AbbTerraAC({"id": "wb", "host": "127.0.0.1", "port": line.port, "unit": 1, **conf})
        try:
            await asyncio.wait_for(check(wb, line), 30)
        finally:
            wb.close()
            server.close()

    asyncio.run(main())


@pytest.fixture
def guard():
    yield set_write_guard
    set_write_guard(None)


# --- registers and their limits -------------------------------------------------------------
@pytest.mark.parametrize("method, value, register, raw", [
    ("set_current_limit", 13.4, 0x4100, 13400),  # mA
    ("set_current_limit", 70, 0x4100, 70000),  # more than one word
    ("set_current_limit", 0, 0x4100, 0),
    ("set_current_limit", -5, 0x4100, 0),  # never a huge unsigned value
    ("set_comm_timeout", 120, 0x4106, 120),
    ("set_comm_timeout", 3, 0x4106, 10),
    ("set_comm_timeout", 100_000, 0x4106, 65535),
    ("set_fallback_limit", 16.9, 0x4109, 16),  # whole amps
    ("set_fallback_limit", 63, 0x4109, 32),
    ("set_fallback_limit", -1, 0x4109, 0),
])
def test_writes_reach_their_register_within_its_limits(method, value, register, raw):
    async def check(wb, line):
        await getattr(wb, method)(value)
        assert line.written == [(register, raw)]

    with_wallbox(check)


@pytest.mark.parametrize("kind", DRIVERS)
def test_a_device_is_read_only_until_writing_is_allowed_for_it(kind):
    conf = {"id": "x", "kind": kind, "host": "192.0.2.1"}
    assert make_driver(conf).writes_allowed is False
    assert make_driver({**conf, "allow_writes": False}).writes_allowed is False


def test_reading_never_writes():
    async def check(wb, line):
        for _ in range(3):
            assert (await wb.update()).online
        assert line.written == []

    with_wallbox(check)


# --- write guard ------------------------------------------------------------------------------
def test_a_replica_that_may_not_write_reads_but_never_writes(guard):
    async def check(wb, line):
        leads = False

        async def fence():
            if not leads:
                raise RuntimeError("nicht führend")

        guard(fence)
        for call in (wb.set_current_limit(16), wb.set_comm_timeout(60), wb.set_fallback_limit(16)):
            with pytest.raises(ModbusError, match="gesperrt: nicht führend"):
                await call
        assert line.written == [] and (await wb.update()).online
        leads = True
        await wb.set_current_limit(6)
        leads = False  # asked for every single write, not once per connection
        with pytest.raises(ModbusError):
            await wb.set_current_limit(16)
        assert line.written == [(0x4100, 6000)]

    with_wallbox(check)


def test_the_guard_is_asked_after_connecting(guard):
    """Its proof is only good for a few seconds, and connecting can take that long."""
    asked = []

    async def fence():
        asked.append(1)

    async def main():
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        server.close()
        await server.wait_closed()
        guard(fence)
        with pytest.raises(ModbusError, match="keine Verbindung"):
            await AbbTerraAC({"id": "wb", "host": "127.0.0.1", "port": port}).set_current_limit(16)

    asyncio.run(main())
    assert asked == []


# --- a disturbed line ---------------------------------------------------------------------------
def test_an_unanswered_write_is_given_up_and_cannot_arrive_late(monkeypatch):
    monkeypatch.setattr(modbus, "WRITE_DEADLINE", 0.2)

    async def check(wb, line):
        wb.conn.timeout = 60  # pymodbus alone would wait and repeat for two minutes
        await wb.set_comm_timeout(120)
        line.mode = "silent"
        with pytest.raises(ModbusError):
            await wb.set_current_limit(16)
        line.mode = "ok"
        # the next, newer value goes out on a new connection; the old one was reset, so what it
        # still had to deliver is gone
        await wb.set_current_limit(6)
        assert line.resets == 1
        assert line.written == [(0x4106, 120), (0x4100, 6000)]

    with_wallbox(check)


def test_a_connection_lost_before_the_answer_is_an_error_and_the_next_call_reconnects():
    async def check(wb, line):
        wb.conn.timeout = 0.2
        assert (await wb.update()).online
        line.mode = "cut"
        with pytest.raises(ModbusError):
            await wb.set_current_limit(6)
        # the device did take it: only the answer was lost, so the write counts as open
        assert set(line.written) == {(0x4100, 6000)}
        assert not (await wb.update()).online and wb.state.last_error
        line.mode = "ok"
        await wb.set_current_limit(10)
        assert line.written[-1] == (0x4100, 10000)
        assert (await wb.update()).online and wb.state.last_error is None

    with_wallbox(check)


def test_a_refused_register_is_an_error_not_a_success():
    async def check(wb, line):
        line.bank.writable.clear()
        with pytest.raises(ModbusError):
            await wb.set_current_limit(6)

    with_wallbox(check)


class _Late:
    """The first answer comes later than the client waits: it answers the repeated request,
    and every further answer is then one request behind."""

    pending = None

    async def handle(self, reader, writer):
        line = self

        class Writer:
            def write(self, frame):
                held, line.pending = line.pending, frame
                if held:
                    writer.write(held)

            async def drain(self):
                await writer.drain()

            def close(self):
                writer.close()

        await super().handle(reader, Writer())


class LateTcp(_Late, ModbusTcpSimServer):
    pass


class LateRtu(_Late, ModbusRtuOverTcpSimServer):
    pass


@pytest.mark.parametrize("line_class, transport", [
    (LateTcp, "tcp"),
    pytest.param(LateRtu, "rtu_over_tcp", marks=pytest.mark.xfail(
        strict=True, raises=AssertionError, reason="BUG HP-9: nach einer verspäteten Antwort gelten die Werte eines Registers für das nächste")),
])
def test_a_late_answer_is_not_taken_for_another_register(line_class, transport):
    async def check(wb, line):
        wb.conn.timeout = 0.2
        state = await wb.update()
        # either the right values or none
        if state.online:
            assert state.values["comm_timeout_s"] in (60, None)
            assert state.values["fallback_limit_a"] in (16, None)

    with_wallbox(check, line_class, transport=transport)


# --- readings -------------------------------------------------------------------------------------
def read(driver, registers):
    async def main():
        bank = Simulator().storage
        for register, words in registers.items():
            bank.put(register, words)
        server = await asyncio.start_server(ModbusTcpSimServer(bank).handle, "127.0.0.1", 0)
        dev = driver({"id": "d", "host": "127.0.0.1", "port": server.sockets[0].getsockname()[1]})
        try:
            state = await dev.update()
            assert state.online, state.last_error
            return state.values
        finally:
            dev.close()
            server.close()

    return asyncio.run(main())


def test_hybrid_at_night_charging_from_the_grid():
    """SMA marks missing values; read as numbers they would be 4 billion percent and watts."""
    v = read(SmaHybrid, {30773: NAN_S32, 30961: NAN_S32, 30771: NAN_S32, 30775: s32(-2900), 31393: [0, 2900], 31395: NAN_U32, 30845: NAN_U32})
    assert v["power_w"] == 0 and v["dc_voltage_a_v"] is None
    assert v["ac_power_w"] == -2900  # into the battery: the sign stays
    assert (v["charge_w"], v["discharge_w"]) == (2900, 0)
    assert v["soc"] is None


@pytest.mark.parametrize("imported, exported, expected", [
    (s32(1500), s32(0), (1500, 0)),
    (s32(-3), s32(2500), (0, 2500)),  # neither side is ever negative
    (NAN_S32, s32(40), (0, 40)),
    (NAN_S32, NAN_S32, None),  # no meter: unknown, not 0 W
])
def test_grid_values_of_the_storage_inverter(imported, exported, expected):
    v = read(SmaStorage, {30865: imported, 30867: exported})
    assert ((v["grid_import_w"], v["grid_export_w"]) if "grid_import_w" in v else None) == expected


def test_energy_meter_takes_only_its_own_meter_and_forgets_old_values(monkeypatch):
    def datagram(serial, watts):
        obis = b"".join(struct.pack(">BBBBI", 0, index, 4, 0, w * 10) for index, w in ((1, watts), (2, 0)))
        body = struct.pack(">HHII", 0x6069, 0x0174, serial, 0) + obis
        return b"SMA\0" + bytes(8) + struct.pack(">HH", len(body), 0x10) + body

    clock = [1_800_000_000.0]
    monkeypatch.setattr("helio.devices.time.time", lambda: clock[0])
    meter = SmaEnergyMeter({"id": "m", "serial": "1900000001", "host": "192.0.2.10"})
    meter._transport = asyncio.DatagramTransport()  # already listening: no socket in this test
    meter.received(datagram(1900000001, 700), "192.0.2.10")
    meter.received(datagram(1900000002, 9000), "192.0.2.10")  # the neighbour's meter
    meter.received(datagram(1900000001, 9000), "192.0.2.99")  # another sender
    full = datagram(1900000001, 9000)
    for cut in range(len(full)):  # a truncated datagram is no reading and no crash
        meter.received(full[:cut], "192.0.2.10")
    assert asyncio.run(meter.poll())["grid_import_w"] == 700
    clock[0] += meter.STALE_S + 1
    with pytest.raises(RuntimeError, match="keine Speedwire-Daten"):
        asyncio.run(meter.poll())
