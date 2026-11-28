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
