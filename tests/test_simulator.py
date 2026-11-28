import asyncio

import pytest

from sonnenwerk.devices import AbbTerraAC, SmaInverter, SmaStorage
from sonnenwerk.simulator.server import ModbusTcpSimServer, Simulator


async def _serve(sim):
    servers = []
    ports = []
    for bank in (sim.inverters["sb30"], sim.storage, sim.wallbox):
        server = await asyncio.start_server(ModbusTcpSimServer(bank).handle, "127.0.0.1", 0)
        servers.append(server)
        ports.append(server.sockets[0].getsockname()[1])
    return servers, ports


def test_drivers_against_simulator():
    async def main():
        sim = Simulator()
        sim.site.car.schedule = lambda ts: None  # keep the car plugged in
        sim.site.car.plugged = True
        sim.site.car.need_wh = 10000
        servers, (p_inv, p_sto, p_wb) = await _serve(sim)
        try:
            inv = SmaInverter({"id": "sb30", "host": "127.0.0.1", "port": p_inv, "unit": 3})
            sto = SmaStorage({"id": "sbs", "host": "127.0.0.1", "port": p_sto, "unit": 3})
            wb = AbbTerraAC({"id": "wb", "host": "127.0.0.1", "port": p_wb, "unit": 1})
            s = await inv.update()
            assert s.online and s.values["status"] == "Ok" and s.values["total_wh"] > 0
            s = await sto.update()
            assert s.online and 0 <= s.values["soc"] <= 100 and s.values["grid_import_total_wh"] > 0
            await wb.set_current_limit(8)
            await wb.set_comm_timeout(30)
            import time

            sim.update(time.time(), 1.0)
            s = await wb.update()
            assert s.online
            assert s.values["current_limit_a"] == pytest.approx(8.0)
            assert s.values["comm_timeout_s"] == 30
            assert s.values["charging"] and s.values["power_w"] == pytest.approx(8 * 230 * 3)
            await wb.set_current_limit(0)  # pause
            sim.update(time.time(), 1.0)
            s = await wb.update()
            assert not s.values["charging"] and s.values["state"] == "C1"
            # writing to a read-only register is refused
            with pytest.raises(Exception):
                await wb.conn.write(0x4006, [1, 2])
            for d in (inv, sto, wb):
                d.close()
        finally:
            for srv in servers:
                srv.close()

    asyncio.run(main())


def test_wallbox_timeout_falls_back():
    from sonnenwerk.simulator.model import Wallbox

    wb = Wallbox(limit_a=0, fallback_a=16, comm_timeout_s=60, last_comm=1000.0)
    assert wb.effective_limit(1030) == 0
    assert wb.effective_limit(1100) == 16


def test_wallbox_timeout_keep_profile():
    from sonnenwerk.simulator.model import Wallbox

    wb = Wallbox(limit_a=0, fallback_a=16, comm_timeout_s=60, last_comm=1000.0, timeout_behaviour="keep")
    assert wb.effective_limit(1100) == 0


def test_fallback_test_against_simulator_all_profiles():
    """The fallback test goes silent twice, once from charging and once from a pause, and
    reads back: verified only when the timeout neither pauses the car nor keeps a pause."""
    from sonnenwerk.controller import ChargeController
    from sonnenwerk.simulator.server import ModbusRtuOverTcpSimServer

    async def run(profile):
        sim = Simulator()
        sim.site.wallbox.timeout_behaviour = profile
        server = await asyncio.start_server(ModbusRtuOverTcpSimServer(sim.wallbox).handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        results = []
        conf = {"comm_timeout_s": 10, "fallback_a": 16, "max_a": 16}
        ctl = ChargeController(lambda: conf, on_fallback_result=results.append)
        ctl.wallbox = AbbTerraAC({"id": "wb", "host": "127.0.0.1", "port": port, "transport": "rtu_over_tcp", "allow_writes": True})
        import sonnenwerk.controller as c

        real_sleep = asyncio.sleep

        async def fast_sleep(seconds):
            # time travel: let the simulated charger see the silence
            import time as _t

            sim.site.wallbox.last_comm -= seconds
            sim.update(_t.time(), 0.0)
            await real_sleep(0)

        c.asyncio.sleep = fast_sleep
        try:
            ctl.start_test("fallback", None, 10)
            await ctl._test_task
        finally:
            c.asyncio.sleep = real_sleep
            ctl.wallbox.close()
            server.close()
        for r in results:
            assert r.pop("fallback_device") == f"127.0.0.1:{port}/1/rtu_over_tcp/abb_v1.7"
        return results, ctl.state.history[0]

    res, test = asyncio.run(run("fallback"))
    assert res == [{"fallback_verified": True, "timeout_safe": True}] and test["passed"]
    # keeps the last limit: a pause would outlive the app, the timeout itself is harmless
    res, test = asyncio.run(run("keep"))
    assert res == [{"fallback_verified": False, "timeout_safe": True}] and not test["passed"]
    # pauses on timeout: the app must use the longest timeout and never pause
    res, test = asyncio.run(run("zero"))
    assert res == [{"fallback_verified": False, "timeout_safe": False}] and not test["timeout_safe"]


def test_inverter_relays_grid_values():
    async def main():
        sim = Simulator()
        servers, (p_inv, _, _) = await _serve(sim)
        try:
            inv = SmaInverter({"id": "sb30", "host": "127.0.0.1", "port": p_inv, "grid_meter": True})
            s = await inv.update()
            assert s.online and "grid_import_w" in s.values and s.values["grid_import_total_wh"] > 0
            inv.close()
        finally:
            for srv in servers:
                srv.close()

    asyncio.run(main())


def test_speedwire_parser():
    import struct

    from sonnenwerk.devices import parse_speedwire

    obis = b"".join([
        bytes([0, 1, 4, 0]) + struct.pack(">I", 12345),  # import 1234.5 W
        bytes([0, 1, 8, 0]) + struct.pack(">Q", 3600 * 1000),  # 1000 Wh
        bytes([0, 2, 4, 0]) + struct.pack(">I", 0),
        bytes([0, 2, 8, 0]) + struct.pack(">Q", 7200 * 1000),
        bytes([144, 0, 0, 0]) + b"\x02\x04\x00R",
        bytes(4),
    ])
    body = struct.pack(">HHI", 0x6069, 0x0174, 3001234567) + struct.pack(">I", 0) + obis
    pkt = b"SMA\0" + bytes.fromhex("000402a000000001") + struct.pack(">H", len(body)) + bytes.fromhex("0010") + body
    v = parse_speedwire(pkt)
    assert v["serial"] == 3001234567 and v["grid_import_w"] == 1234.5 and v["grid_export_w"] == 0
    assert v["grid_import_total_wh"] == 1000 and v["grid_export_total_wh"] == 2000
    assert parse_speedwire(b"garbage") is None


def test_hybrid_driver_against_simulator():
    """Sunny Tripower SE: PV from both DC inputs, AC including the battery, no battery
    total counters (exception 02 on the real device)."""
    from sonnenwerk.devices import SmaHybrid

    async def main():
        sim = Simulator()
        servers, (_, p_sto, _) = await _serve(sim)
        try:
            dev = SmaHybrid({"id": "stp80", "host": "127.0.0.1", "port": p_sto, "unit": 3, "grid_meter": True})
            s = await dev.update()
            assert s.online, s.last_error
            v = s.values
            assert v["charge_total_wh"] is None and v["discharge_total_wh"] is None
            assert v["power_w"] == pytest.approx(sim.site.now["stp80"], abs=2)
            assert 0 <= v["soc"] <= 100 and "grid_import_w" in v
            dev.close()
        finally:
            for srv in servers:
                srv.close()

    asyncio.run(main())


def test_hybrid_house_balance_uses_ac_power():
    from sonnenwerk.engine import _ac_power

    hyb = {"hybrid": True, "power_w": 3000, "values": {"power_w": 3000, "ac_power_w": 4800, "discharge_w": 2000, "charge_w": 0}}
    assert _ac_power(hyb) == 4800
    # no AC value (NaN): estimated from PV and battery
    hyb["values"]["ac_power_w"] = None
    assert _ac_power(hyb) == 5000
    assert _ac_power({"power_w": 1200, "values": {}}) == 1200
