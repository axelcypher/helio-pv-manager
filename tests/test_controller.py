import asyncio

from helio.controller import ChargeController, ControlState, surplus_for_car, target_current

CONF = {
    "mode": "pv", "phases": 3, "min_a": 6, "max_a": 16, "voltage": 230,
    "battery_for_car": False, "battery_min_soc": 50, "battery_priority_soc": 80,
    "bat_max_charge_w": 3700, "bat_max_discharge_w": 3700,
    "start_delay_s": 120, "stop_delay_s": 300, "fallback_a": 16,
    "comm_timeout_s": 120, "heartbeat_s": 30, "storage_control": False,
    "fallback_verified": True, "timeout_safe": True,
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


def _run_pv(st, loads, step=5, start=0):
    """Polls every 5 s with 5200 W PV and the given house loads; the time charging starts, or None."""
    for i, load in enumerate(loads):
        now = start + i * step
        a, st.phase, _ = target_current(snap(5200, load), CONF, st, now)
        if a:
            return now
    return None


def test_cycling_appliance_only_halts_the_start_delay():
    # an oven: 40 s of surplus (4800 W), then 10 s without (2500 W); needs 4140 W
    st = ControlState()
    started = _run_pv(st, ([400] * 8 + [2700] * 2) * 10)
    assert started == 150  # 120 s of surplus plus three dips of 10 s


def test_no_start_during_a_dip():
    st = ControlState()
    _run_pv(st, [400] * 24)  # 0..115 s
    a, phase, reason = target_current(snap(5200, 2700), CONF, st, 120)
    assert a == 0 and phase == "waiting" and "verschiebt sich" in reason


def test_longer_dip_restarts_the_start_delay():
    st = ControlState()
    assert _run_pv(st, [400] * 10 + [2700] * 8) is None  # 40 s without surplus
    assert st.surplus_since is None and st.dip_since is None and st.phase == "paused"
    assert _run_pv(st, [400] * 40, start=90) == 210


def test_mostly_missing_surplus_never_starts():
    # 5 s of surplus, then 30 s without: the dips add up
    assert _run_pv(ControlState(), ([400] + [4700] * 6) * 200) is None


def test_gap_during_a_dip_restarts_the_start_delay():
    # "Aus" for an hour, or the wallbox offline: the surplus of that time is unknown
    st = ControlState()
    _run_pv(st, [400] * 20 + [2700])
    assert target_current(snap(5200, 400), CONF, st, 3700)[:2] == (0.0, "waiting")
    target_current(snap(5200, 400), {**CONF, "mode": "off"}, st, 3790)
    assert target_current(snap(5200, 400), CONF, st, 7400)[:2] == (0.0, "waiting")


def test_wallbox_offline_restarts_the_start_delay():
    async def main():
        ctl = ChargeController(lambda: CONF)
        ctl.wallbox = FakeWallbox()
        wb = {"plugged": True, "comm_timeout_s": 120}
        for t in range(0, 100, 5):
            await ctl.tick(snap(5200, 400, wallbox=wb), now=t)
        for t in range(100, 150, 5):
            await ctl.tick(snap(5200, 400), now=t)
        await ctl.tick(snap(5200, 400, wallbox=wb), now=150)
        assert ctl.state.phase == "waiting"

    asyncio.run(main())


def test_wallbox_offline_while_charging_goes_on_without_a_new_delay():
    async def main():
        ctl = ChargeController(lambda: CONF)
        ctl.wallbox = FakeWallbox()
        wb = {"plugged": True, "comm_timeout_s": 120}
        for t in range(0, 130, 5):
            await ctl.tick(snap(5200, 400, wallbox=wb), now=t)
        assert ctl.state.phase == "charging"
        for t in range(130, 190, 5):
            await ctl.tick(snap(5200, 400), now=t)
        await ctl.tick(snap(5200, 400, wallbox=wb), now=190)
        assert ctl.state.phase == "charging"

    asyncio.run(main())


def test_wallbox_back_during_a_deficit_needs_the_full_delay():
    async def main():
        ctl = ChargeController(lambda: CONF)
        ctl.wallbox = FakeWallbox()
        wb = {"plugged": True, "comm_timeout_s": 120}
        for t in range(0, 200, 5):
            await ctl.tick(snap(5200, 400, wallbox=wb), now=t)
        assert ctl.state.phase == "charging"
        await ctl.tick(snap(5200, 400), now=200)
        await ctl.tick(snap(500, 400, wallbox=wb), now=205)
        assert ctl.state.phase == "paused"
        await ctl.tick(snap(5200, 400, wallbox=wb), now=210)
        assert ctl.state.phase == "waiting"

    asyncio.run(main())


def _ticks(ctl, conf, steps):
    """Runs (time, mode, PV) steps through the control loop, wallbox plugged in unless PV is None."""
    async def main():
        phases = []
        for t, mode, pv in steps:
            conf["mode"] = mode
            wb = {} if pv is None else {"wallbox": {"plugged": True, "comm_timeout_s": 120}}
            await ctl.tick(snap(pv or 0, 400, **wb), now=t)
            phases.append(ctl.state.phase)
        return phases

    return asyncio.run(main())


def test_dip_before_a_charge_does_not_cut_the_stop_delay():
    conf = dict(CONF)
    ctl = ChargeController(lambda: conf)
    ctl.wallbox = FakeWallbox()
    steps = [(t, "pv", 5200) for t in range(0, 60, 5)] + [(60, "pv", 500), (65, "now", 500), (70, "now", 500)]
    phases = _ticks(ctl, conf, steps + [(t, "pv", 500) for t in range(75, 200, 5)])
    assert phases[-25:] == ["charging"] * 25


def test_failed_write_while_waiting_counts_as_a_dip():
    class Failing(FakeWallbox):
        fail = False

        async def set_current_limit(self, a):
            if self.fail:
                raise OSError("Schreibfehler")

    # a short failure halts the delay; a failure followed by an hour offline restarts it
    for gap, expected in ((5, "charging"), (3600, "waiting")):
        conf = {**CONF, "heartbeat_s": 0}
        ctl = ChargeController(lambda c=conf: c)
        ctl.wallbox = wb = Failing()
        _ticks(ctl, conf, [(t, "pv", 5200) for t in range(0, 105, 5)])
        wb.fail = True
        assert _ticks(ctl, conf, [(105, "pv", 5200)]) == ["fallback"]
        wb.fail = False
        back = 105 + gap
        assert _ticks(ctl, conf, [(back - 1, "pv", None)] + [(back + t, "pv", 5200) for t in (0, 5, 10, 15, 20)])[-1] == expected


def test_modes():
    st = ControlState()
    assert target_current(snap(0, 500), {**CONF, "mode": "now"}, st, 0)[0] == 16
    assert target_current(snap(0, 500), {**CONF, "mode": "off"}, st, 0)[0] == 0
    assert target_current(snap(0, 500), {**CONF, "mode": "minpv"}, st, 0)[0] == 6
    assert target_current(snap(20000, 500), {**CONF, "mode": "minpv"}, st, 0)[0] == 16


class FakeWallbox:
    writes_allowed = True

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


def test_no_pause_until_fallback_verified():
    async def main():
        conf = {**CONF, "fallback_verified": False}
        ctl = ChargeController(lambda: conf)
        wb = FakeWallbox()
        ctl.wallbox = wb
        await ctl.tick(snap(0, 500, wallbox={"plugged": True, "current_limit_a": 16}), now=1)
        assert wb.writes[-1] == 6 and ctl.state.pause_blocked
        conf["fallback_verified"] = True
        await ctl.tick(snap(0, 500, wallbox={"plugged": True, "current_limit_a": 6}), now=2)
        assert wb.writes[-1] == 6  # stop delay
        await ctl.tick(snap(0, 500, wallbox={"plugged": True, "current_limit_a": 6}), now=400)
        assert wb.writes[-1] == 0 and not ctl.state.pause_blocked

    asyncio.run(main())


def test_writes_need_device_permission_and_control():
    async def main():
        ctl = ChargeController(lambda: dict(CONF))
        wb = FakeWallbox()
        wb.writes_allowed = False
        ctl.wallbox = wb
        await ctl.tick(snap(0, 500, wallbox={"plugged": True, "current_limit_a": 16}), now=1)
        assert wb.writes == [] and wb.timeout is None and ctl.state.phase == "disabled"
        import pytest

        with pytest.raises(RuntimeError):
            ctl.start_test("current", 8, 10)
        wb.writes_allowed = True
        ctl.enabled = False
        with pytest.raises(RuntimeError):
            ctl.start_test("current", 8, 10)
        assert ctl.state.test is None

    asyncio.run(main())


class FakeConn:
    def __init__(self):
        self.writes = []
        self.fail = False

    async def write(self, addr, values):
        if self.fail:
            raise OSError("offline")
        self.writes.append((addr, values))


class FakeStorage:
    writes_allowed = True

    def __init__(self, host="10.0.0.1"):
        self.conn = FakeConn()
        self.conf = {"host": host, "port": 502, "unit": 3}

    def close(self):
        pass


def _storage_snap(**kw):
    s = snap(0, 5000, ev=4000, soc=90, wallbox={"plugged": True, "current_limit_a": 16}, storage={"soc": 90})
    s.update(kw)
    return s


def test_battery_hold_persists_and_release_is_retried():
    from helio.db import Database

    async def main():
        db = Database(":memory:")
        conf = {**CONF, "storage_control": True, "mode": "now"}
        ctl = ChargeController(lambda: conf, db=db)
        ctl.wallbox, ctl.storage = FakeWallbox(), FakeStorage()
        await ctl.tick(_storage_snap(), now=1)
        assert ctl.state.storage_hold and ctl.storage.conn.writes[-1] == (40151, [0, 802])
        # crash: a new controller reads the hold from the database and releases it
        ctl2 = ChargeController(lambda: conf, db=db)
        ctl2.wallbox, ctl2.storage = FakeWallbox(), FakeStorage()
        assert ctl2.state.storage_hold
        ctl2.storage.conn.fail = True
        await ctl2.tick(_storage_snap(wallbox=None), now=2)  # wallbox gone: release wanted
        assert ctl2.state.storage_hold and ctl2.state.storage_error  # failed, kept for retry
        ctl2.storage.conn.fail = False
        await ctl2.tick(_storage_snap(wallbox=None), now=3)
        assert not ctl2.state.storage_hold and ctl2.storage.conn.writes[-1] == (40151, [0, 803])
        assert not ChargeController(lambda: conf, db=db).state.storage_hold

    asyncio.run(main())


def test_storage_error_does_not_rewrite_wallbox_timeout():
    async def main():
        conf = {**CONF, "storage_control": True, "mode": "now"}
        ctl = ChargeController(lambda: conf)
        ctl.wallbox, ctl.storage = FakeWallbox(), FakeStorage()
        ctl.storage.conn.fail = True
        calls = []
        orig = ctl.wallbox.set_comm_timeout

        async def counting(s):
            calls.append(s)
            await orig(s)

        ctl.wallbox.set_comm_timeout = counting
        for t in range(5):
            await ctl.tick(_storage_snap(wallbox={"plugged": True, "current_limit_a": 16, "comm_timeout_s": 120}), now=t)
        assert len(calls) == 1 and ctl.state.phase == "charging"

    asyncio.run(main())


def test_longest_timeout_until_timeout_proven_safe():
    async def main():
        for safe, expected in ((None, 65535), (False, 65535), (True, 120)):
            conf = {**CONF, "timeout_safe": safe}
            ctl = ChargeController(lambda: conf)
            ctl.wallbox = FakeWallbox()
            await ctl.tick(snap(0, 500, wallbox={"plugged": False, "current_limit_a": 16}), now=1)
            assert ctl.wallbox.timeout == expected

    asyncio.run(main())


def test_safety_mode_explains_slow_charging():
    async def main():
        conf = {**CONF, "fallback_verified": False}
        ctl = ChargeController(lambda: conf)
        ctl.wallbox = FakeWallbox()
        await ctl.tick(snap(0, 500, wallbox={"plugged": True, "current_limit_a": 6}), now=1)
        assert ctl.wallbox.writes[-1] == 6 and ctl.state.pause_blocked
        assert "Sicherheitsmodus" in ctl.state.reason

    asyncio.run(main())


def test_battery_hold_is_renewed_and_reported_when_ineffective():
    async def main():
        conf = {**CONF, "storage_control": True, "mode": "now"}
        events = []

        async def emit(*a, **k):
            events.append(a)

        ctl = ChargeController(lambda: conf, emit)
        ctl.wallbox, ctl.storage = FakeWallbox(), FakeStorage()
        s = _storage_snap(storage={"soc": 90, "discharge_w": 3000}, bat_discharge_w=3000)
        await ctl.tick(s, now=0)
        holds = lambda: sum(1 for w in ctl.storage.conn.writes if w == (40151, [0, 802]))  # noqa: E731
        assert holds() == 1
        # the battery keeps discharging (e.g. the device restarted and forgot the setpoint)
        for t in range(5, 100, 5):
            await ctl.tick(s, now=t)
        assert holds() > 2
        assert ctl.state.storage_error and "wirkt nicht" in ctl.state.storage_error
        assert any(e[1] == "storage" for e in events)
        # without discharge: renewed only every minute, error cleared
        quiet = _storage_snap(storage={"soc": 90, "discharge_w": 0})
        n = holds()
        for t in range(100, 160, 5):
            await ctl.tick(quiet, now=t)
        assert holds() <= n + 1 and ctl.state.storage_error is None

    asyncio.run(main())


def test_hold_from_other_device_is_not_released_on_this_one():
    from helio.db import Database

    async def main():
        db = Database(":memory:")
        db.execute("INSERT INTO meta (key, value) VALUES ('storage_hold', '127.0.0.1:1504/3')")
        conf = {**CONF, "storage_control": True}
        ctl = ChargeController(lambda: conf, db=db)
        ctl.wallbox, ctl.storage = FakeWallbox(), FakeStorage(host="192.0.2.17")
        await ctl.tick(_storage_snap(ev_w=0), now=1)
        assert ctl.storage.conn.writes == [] and not ctl.state.storage_hold

    asyncio.run(main())


class ConfWallbox(FakeWallbox):
    def __init__(self, host):
        super().__init__()
        self.conf = {"host": host, "port": 8080, "unit": 1, "transport": "rtu_over_tcp", "register_map": "abb_v1.7"}


def test_test_result_counts_only_for_the_tested_charger():
    """A fallback test passed on the simulator must not allow pausing the real charger."""
    async def main():
        sim_id = "helio-sim:1505/1/rtu_over_tcp/abb_v1.7"
        conf = {**CONF, "fallback_device": sim_id}
        ctl = ChargeController(lambda: conf)
        ctl.wallbox = ConfWallbox("192.0.2.90")
        assert not ctl.verified(conf) and ctl.timeout_safe(conf) is None
        await ctl.tick(snap(0, 500, wallbox={"plugged": True, "current_limit_a": 6}), now=1)
        assert ctl.wallbox.timeout == 65535 and ctl.wallbox.writes[-1] == 6  # no pause
        conf["fallback_device"] = "192.0.2.90:8080/1/rtu_over_tcp/abb_v1.7"
        assert ctl.verified(conf)

    asyncio.run(main())


def test_restore_writes_back_the_original_timeout():
    from helio.db import Database

    async def main():
        conf = {**CONF, "timeout_safe": None}
        ctl = ChargeController(lambda: conf, db=Database(":memory:"))
        ctl.wallbox = ConfWallbox("192.0.2.90")
        await ctl.tick(snap(0, 500, wallbox={"plugged": False, "current_limit_a": 16, "comm_timeout_s": 60}), now=1)
        assert ctl.wallbox.timeout == 65535
        await ctl.restore()
        # not proven safe: the longest timeout stays, a short one could pause the car
        assert ctl.wallbox.timeout == 65535 and ctl.wallbox.writes[-1] == 16
        conf.update(timeout_safe=True, fallback_device="192.0.2.90:8080/1/rtu_over_tcp/abb_v1.7")
        await ctl.restore()
        assert ctl.wallbox.timeout == 60

    asyncio.run(main())


def test_safety_override_allows_pausing_without_a_passed_test():
    """The owner's deliberate override: pause (and "Aus") although the test did not pass;
    the longest timeout stays, the test result is not touched."""
    async def main():
        conf = {**CONF, "fallback_verified": False, "timeout_safe": None, "safety_override": True}
        ctl = ChargeController(lambda: conf)
        ctl.wallbox = FakeWallbox()
        await ctl.tick(snap(0, 500, wallbox={"plugged": True, "current_limit_a": 6}), now=1)
        assert ctl.wallbox.writes[-1] == 0 and not ctl.state.pause_blocked
        assert ctl.wallbox.timeout == 65535 and not ctl.verified(conf)
        conf["mode"] = "off"
        await ctl.tick(snap(20000, 500, wallbox={"plugged": True, "current_limit_a": 0}), now=2)
        assert ctl.wallbox.writes[-1] == 0 and ctl.state.reason == "Laden ausgeschaltet"
        conf["safety_override"] = False
        await ctl.tick(snap(20000, 500, wallbox={"plugged": True, "current_limit_a": 0}), now=3)
        assert ctl.wallbox.writes[-1] == 6 and ctl.state.pause_blocked  # back in safety mode

    asyncio.run(main())


class FallbackWallbox(FakeWallbox):
    def __init__(self):
        super().__init__()
        self.fallback_writes = []

    async def set_fallback_limit(self, a):
        self.fallback_writes.append(a)


def test_fallback_limit_follows_the_fallback_current():
    """Firmware 1.8+: the charger's own fallback limit is kept at the fallback current, at
    most three tries in a row for a charger that does not take it; old firmware: nothing."""
    async def main():
        conf = dict(CONF)
        ctl = ChargeController(lambda: conf)
        ctl.wallbox = FallbackWallbox()
        wb = {"plugged": False, "current_limit_a": 16, "comm_timeout_s": 120, "fallback_limit_a": 0}
        await ctl.tick(snap(0, 500, wallbox=wb), now=1)
        assert ctl.wallbox.fallback_writes == [16]
        for t in range(2, 8):
            await ctl.tick(snap(0, 500, wallbox=wb), now=t)
        assert ctl.wallbox.fallback_writes == [16, 16, 16]
        await ctl.tick(snap(0, 500, wallbox={**wb, "fallback_limit_a": 16}), now=9)
        assert len(ctl.wallbox.fallback_writes) == 3 and ctl.fallback_mismatch == 0
        ctl.wallbox.fallback_writes.clear()
        await ctl.tick(snap(0, 500, wallbox={**wb, "fallback_limit_a": None}), now=10)
        assert ctl.wallbox.fallback_writes == []

    asyncio.run(main())


def test_fallback_limit_error_does_not_stop_the_control():
    async def main():
        ctl = ChargeController(lambda: dict(CONF))
        ctl.wallbox = FallbackWallbox()

        async def broken(a):
            raise OSError("refused")

        ctl.wallbox.set_fallback_limit = broken
        await ctl.tick(snap(0, 500, wallbox={"plugged": False, "current_limit_a": 16, "fallback_limit_a": 0}), now=1)
        assert ctl.wallbox.writes == [16] and ctl.state.phase == "idle"

    asyncio.run(main())


def test_no_battery_hold_on_a_hybrid():
    """The external setpoint of a Sunny Tripower SE limits its whole AC output (PV too)."""
    async def main():
        conf = {**CONF, "storage_control": True, "mode": "now"}
        ctl = ChargeController(lambda: conf)
        ctl.wallbox, ctl.storage = FakeWallbox(), FakeStorage()
        ctl.storage.kind = "sma_hybrid"
        await ctl.tick(_storage_snap(), now=1)
        assert ctl.storage.conn.writes == [] and not ctl.state.storage_hold

    asyncio.run(main())
