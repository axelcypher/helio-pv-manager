import asyncio

import pytest

from helio.devices import AbbTerraAC, SmaInverter, SmaStorage
from helio.simulator.server import ModbusTcpSimServer, Simulator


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
    from helio.simulator.model import Wallbox

    wb = Wallbox(limit_a=0, fallback_a=16, comm_timeout_s=60, last_comm=1000.0)
    assert wb.effective_limit(1030) == 0
    assert wb.effective_limit(1100) == 16


def test_wallbox_timeout_keep_profile():
    from helio.simulator.model import Wallbox

    wb = Wallbox(limit_a=0, fallback_a=16, comm_timeout_s=60, last_comm=1000.0, timeout_behaviour="keep")
    assert wb.effective_limit(1100) == 0


def _run_fallback_test(profile, fallback_a=16, **wallbox):
    """The fallback test against the simulated charger, with the silence time-travelled.
    Returns the reported results, the test record and the simulated charger."""
    from helio.controller import ChargeController
    from helio.simulator.server import ModbusRtuOverTcpSimServer

    async def run():
        sim = Simulator()
        sim.site.wallbox.timeout_behaviour = profile
        for key, value in wallbox.items():
            setattr(sim.site.wallbox, key, value)
        sim.site.car.schedule = lambda ts: None  # keep the car plugged in and wanting energy
        sim.site.car.plugged = True
        sim.site.car.need_wh = 30000
        import time as _t

        sim.update(_t.time(), 0.0)  # registers of the chosen firmware profile
        server = await asyncio.start_server(ModbusRtuOverTcpSimServer(sim.wallbox).handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        results = []
        conf = {"comm_timeout_s": 10, "fallback_a": fallback_a, "max_a": 16}
        ctl = ChargeController(lambda: conf, on_fallback_result=results.append)
        ctl.wallbox = AbbTerraAC({"id": "wb", "host": "127.0.0.1", "port": port, "transport": "rtu_over_tcp", "allow_writes": True})
        import helio.controller as c

        real_sleep = asyncio.sleep

        async def fast_sleep(seconds):
            # time travel: let the simulated charger see the silence, the car react
            import time as _t

            sim.site.wallbox.last_comm -= seconds
            sim.update(_t.time(), 1.0)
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
        return results, ctl.state.history[0], sim.site.wallbox

    return asyncio.run(run())


def test_fallback_test_against_simulator_all_profiles():
    """The fallback test goes silent twice, once from charging and once from a pause, and
    reads back: verified only when the timeout neither pauses the car nor keeps a pause."""
    res, test, _ = _run_fallback_test("fallback")
    assert res == [{"fallback_verified": True, "timeout_safe": True}] and test["passed"], test["log"]
    # keeps the last limit: a pause would outlive the app, the timeout itself is harmless
    res, test, _ = _run_fallback_test("keep")
    assert res == [{"fallback_verified": False, "timeout_safe": True}] and not test["passed"]
    # pauses on timeout: the app must use the longest timeout and never pause
    res, test, _ = _run_fallback_test("zero")
    assert res == [{"fallback_verified": False, "timeout_safe": False}] and not test["timeout_safe"]


def test_fallback_test_writes_the_fallback_limit():
    """Firmware 1.8+: the test sets the charger's fallback limit to the fallback current and
    leaves it there; after the timeout the charger charges with it."""
    res, test, wb = _run_fallback_test("fallback", fallback_a=12)
    assert wb.fallback_a == 12 and res[0]["fallback_verified"]
    assert any("Rückfallgrenze 12 A übernommen" in line["text"] for line in test["log"])
    assert any("Firmware 1.8.0" in line["text"] for line in test["log"])


def test_fallback_test_is_invalid_when_the_timeout_is_not_taken():
    """A charger that keeps its long timeout never notices a 25 s silence: no verdict, and an
    earlier result is reset instead of kept."""
    res, test, _ = _run_fallback_test("keep", applies_timeout_write=False)
    assert res == [{"fallback_verified": False, "timeout_safe": None}]
    assert test["result"].startswith("Fehler: Test ungültig") and "Timeout nicht" in test["result"]
    assert "passed" not in test


def test_fallback_test_resets_results_when_the_setup_write_fails():
    """Readable but refused fallback limit (or any failed setup write): no verdict, reset."""
    import helio.devices as d

    async def refused(self, amps):
        raise d.ModbusError("Exception 02")

    original = d.AbbTerraAC.set_fallback_limit
    d.AbbTerraAC.set_fallback_limit = refused
    try:
        res, test, _ = _run_fallback_test("fallback")
    finally:
        d.AbbTerraAC.set_fallback_limit = original
    assert res == [{"fallback_verified": False, "timeout_safe": None}]
    assert test["result"].startswith("Fehler:")


def test_fallback_test_on_old_firmware_explains_the_fix():
    res, test, _ = _run_fallback_test("keep", has_fallback_register=False)
    assert res == [{"fallback_verified": False, "timeout_safe": True}]
    assert "von dieser Firmware nicht unterstützt" in test["log"][1]["text"]
    assert "ab Firmware 1.8" in test["result"]


def test_driver_reads_firmware_and_fallback_limit():
    async def main():
        sim = Simulator()
        servers, (_, _, p_wb) = await _serve(sim)
        try:
            wb = AbbTerraAC({"id": "wb", "host": "127.0.0.1", "port": p_wb, "unit": 1})
            v = await wb.poll()
            assert v["firmware"] == "1.8.0" and v["fallback_limit_a"] == 16 and v["fallback_supported"]
            await wb.set_fallback_limit(10)
            import time

            sim.update(time.time(), 0.0)
            assert (await wb.poll())["fallback_limit_a"] == 10
            # older firmware: Exception 02, reported as unsupported and not asked again
            sim.site.wallbox.has_fallback_register = False
            sim.update(time.time(), 0.0)
            v = await wb.poll()
            assert v["fallback_limit_a"] is None and v["fallback_supported"] is False
            with pytest.raises(Exception):
                await wb.set_fallback_limit(10)
            wb.close()
        finally:
            for srv in servers:
                srv.close()

    asyncio.run(main())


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

    from helio.devices import parse_speedwire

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
    from helio.devices import SmaHybrid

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
    from helio.engine import _ac_power

    hyb = {"hybrid": True, "power_w": 3000, "values": {"power_w": 3000, "ac_power_w": 4800, "discharge_w": 2000, "charge_w": 0}}
    assert _ac_power(hyb) == 4800
    # no AC value (NaN): estimated from PV and battery
    hyb["values"]["ac_power_w"] = None
    assert _ac_power(hyb) == 5000
    assert _ac_power({"power_w": 1200, "values": {}}) == 1200
