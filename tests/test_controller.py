import asyncio

from sonnenwerk.controller import ChargeController, ControlState, surplus_for_car, target_current

CONF = {
    "mode": "pv", "phases": 3, "min_a": 6, "max_a": 16, "voltage": 230,
    "battery_for_car": False, "battery_min_soc": 50, "battery_priority_soc": 80,
    "bat_max_charge_w": 3700, "bat_max_discharge_w": 3700,
    "start_delay_s": 120, "stop_delay_s": 300, "fallback_a": 16,
    "comm_timeout_s": 120, "heartbeat_s": 30, "storage_control": False,
}


def snap(pv, load, ev=0.0, soc=90, **kw):
    return {"pv_w": pv, "load_w": load, "ev_w": ev, "soc": soc, "bat_discharge_w": 0, "bat_charge_w": 0, **kw}


def test_surplus_respects_battery_priority_and_permission():
    c = dict(CONF)
    assert surplus_for_car(snap(6000, 1000, soc=90), c) == 5000
    assert surplus_for_car(snap(6000, 1000, soc=50), c) == 5000 - 3700
    c["battery_for_car"] = True
    assert surplus_for_car(snap(6000, 1000, soc=90), c) == 5000 + 3700
    assert surplus_for_car(snap(6000, 1000, soc=40), c) == 5000 - 3700  # below min SoC: no help


def test_pv_mode_start_and_stop_delays():
    st = ControlState()
    c = dict(CONF)
    a, phase, _ = target_current(snap(7000, 500), c, st, now=0)
    assert a == 0 and phase == "waiting"
    a, phase, _ = target_current(snap(7000, 500), c, st, now=130)
    assert phase == "charging" and a == 9  # 6500 W / 690 W per A
    st.phase = "charging"
    # clouds: below minimum, keeps min current until the stop delay is over
    a, phase, _ = target_current(snap(2000, 500 + 6 * 690, ev=6 * 690), c, st, now=200)
    assert a == 6 and phase == "charging"
    a, phase, _ = target_current(snap(2000, 500 + 6 * 690, ev=6 * 690), c, st, now=520)
    assert a == 0 and phase == "paused"


def test_modes():
    st = ControlState()
    assert target_current(snap(0, 500), {**CONF, "mode": "now"}, st, 0)[0] == 16
    assert target_current(snap(0, 500), {**CONF, "mode": "off"}, st, 0)[0] == 0
    assert target_current(snap(0, 500), {**CONF, "mode": "minpv"}, st, 0)[0] == 6
    assert target_current(snap(20000, 500), {**CONF, "mode": "minpv"}, st, 0)[0] == 16


class FakeWallbox:
    def __init__(self):
        self.writes = []
        self.timeout = None

    async def set_current_limit(self, a):
        self.writes.append(a)

    async def set_comm_timeout(self, s):
        self.timeout = s


def test_failsafe_unplugged_and_restore():
    async def main():
        conf = dict(CONF)
        ctl = ChargeController(lambda: conf)
        wb = FakeWallbox()
        ctl.wallbox = wb
        s = snap(0, 500, wallbox={"plugged": False, "current_limit_a": 16})
        await ctl.tick(s, now=1)
        assert wb.timeout == 120
        assert wb.writes == [16]  # no car: fallback current
        s = snap(0, 500, wallbox={"plugged": True, "current_limit_a": 16})
        await ctl.tick(s, now=2)
        assert wb.writes[-1] == 0  # pv mode without sun: pause, never stop
        await ctl.tick(s, now=3)
        assert len(wb.writes) == 2  # unchanged target: no write before the heartbeat
        await ctl.tick(s, now=40)
        assert len(wb.writes) == 3  # heartbeat
        await ctl.restore()
        assert wb.writes[-1] == 16

    asyncio.run(main())


def test_wallbox_offline_does_not_write():
    async def main():
        ctl = ChargeController(lambda: dict(CONF))
        wb = FakeWallbox()
        ctl.wallbox = wb
        await ctl.tick(snap(0, 500, wallbox=None), now=1)
        assert wb.writes == [] and ctl.state.phase == "fallback"

    asyncio.run(main())
