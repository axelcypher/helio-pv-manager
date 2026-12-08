"""Charging by the car's state of charge (helio-obd): "laden bis" and "mindestens"."""

import asyncio

import pytest

from helio.controller import ChargeController, ControlState, car_for_control, car_rule, car_soc_valid
from helio.config import Config
from helio.settings import defaults
from helio.validation import Invalid, check_charging

CONF = {
    "mode": "pv", "phases": 3, "min_a": 6, "max_a": 16, "voltage": 230,
    "battery_for_car": False, "battery_min_soc": 50, "battery_priority_soc": 80,
    "bat_max_charge_w": 3700, "bat_max_discharge_w": 3700,
    "start_delay_s": 0, "stop_delay_s": 300, "fallback_a": 16,
    "comm_timeout_s": 120, "heartbeat_s": 30, "storage_control": False,
    "fallback_verified": True, "timeout_safe": True,
    "car_target_soc": 80, "car_min_soc": 30,
}

PLUGGED = {"plugged": True, "current_limit_a": 16}


class FakeWallbox:
    writes_allowed = True

    def __init__(self):
        self.writes = []
        self.timeout = None

    async def set_current_limit(self, a):
        self.writes.append(a)

    async def set_comm_timeout(self, s):
        self.timeout = s


def car(soc, soc_time, at_wallbox=True, name="Testauto", **kw):
    return {"id": "car", "name": name, "soc": soc, "soc_time": soc_time, "at_wallbox": at_wallbox, "online": True, **kw}


def snap(pv=0.0, load=500.0, vehicles=None, wallbox=PLUGGED, ev=0.0):
    return {"pv_w": pv, "load_w": load, "ev_w": ev, "soc": 90, "bat_discharge_w": 0, "bat_charge_w": 0,
            "wallbox": wallbox, "vehicles": vehicles or []}


async def reach(ctl, soc, t, name="Testauto"):
    """The car charges from soc - 2 to soc while the session energy grows: proven at the wallbox."""
    await ctl.tick(snap(vehicles=[car(soc - 2, t, name=name)], wallbox={**PLUGGED, "session_wh": 1000}), now=t)
    await ctl.tick(snap(vehicles=[car(soc, t + 10, name=name)], wallbox={**PLUGGED, "session_wh": 1200}), now=t + 10)


def controller(conf):
    ctl = ChargeController(lambda: conf)
    ctl.wallbox = FakeWallbox()
    return ctl


def run(coro):
    return asyncio.run(coro)


def test_car_for_control_prefers_the_marked_car_else_the_only_one():
    a, b = car(50, 1, at_wallbox=False), car(60, 1, at_wallbox=True)
    assert car_for_control([a, b]) is b
    assert car_for_control([a]) is a  # a paused car sleeps and is not marked
    assert car_for_control([a, car(70, 1, at_wallbox=False)]) is None  # two cars, none marked
    assert car_for_control([]) is None and car_for_control(None) is None


def test_only_a_value_measured_since_the_plug_in_counts():
    assert car_soc_valid(car(50, 1000), plugged_since=1000)
    assert car_soc_valid(car(50, 900), plugged_since=1000)  # clock skew tolerance
    assert not car_soc_valid(car(50, 500), plugged_since=1000)  # from before a drive
    assert not car_soc_valid(car(None, 1000), plugged_since=1000)
    assert not car_soc_valid(car(50, None), plugged_since=1000)
    assert not car_soc_valid(car(50, 1000), plugged_since=None)


def test_target_pauses_and_stays_until_unplugged():
    async def main():
        conf = {**CONF, "mode": "now"}
        ctl = controller(conf)
        wb = ctl.wallbox
        await ctl.tick(snap(vehicles=[car(70, 10)]), now=10)
        assert wb.writes[-1] == 16 and ctl.state.car["rule"] is None
        await reach(ctl, 80, 10)
        assert wb.writes[-1] == 0 and ctl.state.phase == "paused" and ctl.state.car["target_soc"] == 80
        assert ctl.state.car["rule"] == "target" and "Ziel erreicht" in ctl.state.reason
        # paused: the car sleeps, the adapter no longer marks it; the old value stays below
        # the target once the car's own display settles; the pause holds anyway
        await ctl.tick(snap(vehicles=[car(79, 20, at_wallbox=False)]), now=60)
        assert wb.writes[-1] == 0 and ctl.state.car["rule"] == "target"
        # unplugged and plugged again: decided afresh, the old value does not count
        await ctl.tick(snap(vehicles=[car(79, 20, at_wallbox=False)], wallbox={"plugged": False, "current_limit_a": 0}), now=1000)
        assert wb.writes[-1] == 16 and ctl.state.car is None
        await ctl.tick(snap(vehicles=[car(79, 20, at_wallbox=False)]), now=1010)
        assert wb.writes[-1] == 16 and ctl.state.car["valid"] is False

    run(main())


def test_changed_target_is_decided_again():
    async def main():
        conf = {**CONF, "mode": "now"}
        ctl = controller(conf)
        await reach(ctl, 80, 10)
        assert ctl.wallbox.writes[-1] == 0
        conf["car_target_soc"] = 90
        await ctl.tick(snap(vehicles=[car(80, 10, at_wallbox=False)]), now=20)
        assert ctl.wallbox.writes[-1] == 16 and ctl.state.car["rule"] is None

    run(main())


def test_target_100_means_no_limit():
    async def main():
        ctl = controller({**CONF, "mode": "now", "car_target_soc": 100})
        await ctl.tick(snap(vehicles=[car(100, 10)]), now=10)
        assert ctl.wallbox.writes[-1] == 16

    run(main())


def test_target_without_a_passed_fallback_test_keeps_charging_slowly():
    async def main():
        ctl = controller({**CONF, "mode": "now", "fallback_verified": False})
        await reach(ctl, 85, 10)
        assert ctl.wallbox.writes[-1] == 6 and ctl.state.pause_blocked
        assert "Ziel erreicht" in ctl.state.reason and "langsam weiter" in ctl.state.reason

    run(main())


def test_minimum_charges_fully_without_sun_until_reached():
    async def main():
        ctl = controller(dict(CONF))  # pv mode, no sun
        await ctl.tick(snap(vehicles=[car(20, 10)]), now=10)
        assert ctl.wallbox.writes[-1] == 16 and ctl.state.car["rule"] == "min"
        await ctl.tick(snap(vehicles=[car(29, 20)]), now=20)
        assert ctl.wallbox.writes[-1] == 16
        # reached: back to "Nur Sonnenstrom", which pauses without sun after the stop delay
        await ctl.tick(snap(vehicles=[car(30, 30)]), now=30)
        assert ctl.state.car["rule"] is None and ctl.state.deficit_since == 30

    run(main())


def test_minimum_does_not_override_off():
    async def main():
        ctl = controller({**CONF, "mode": "off"})
        await ctl.tick(snap(vehicles=[car(10, 10)]), now=10)
        assert ctl.wallbox.writes[-1] == 0 and ctl.state.car["rule"] is None

    run(main())


def test_value_from_before_the_plug_in_changes_nothing():
    async def main():
        ctl = controller({**CONF, "mode": "now"})
        # a value of 90 % from before the drive: the car may be nearly empty now
        await ctl.tick(snap(vehicles=[car(90, 1)]), now=1000)
        assert ctl.wallbox.writes[-1] == 16 and ctl.state.car["valid"] is False

    run(main())


def test_without_an_adapter_the_mode_alone_decides():
    async def main():
        ctl = controller({**CONF, "mode": "now"})
        await ctl.tick(snap(vehicles=[]), now=10)
        assert ctl.wallbox.writes[-1] == 16 and ctl.state.car is None

    run(main())


def test_target_event_once():
    events = []

    async def emit(level, category, message, device=None):
        events.append(category)

    async def main():
        conf = {**CONF, "mode": "now"}
        ctl = ChargeController(lambda: conf, emit=emit)
        ctl.wallbox = FakeWallbox()
        await reach(ctl, 81, 10)
        for t in (30, 40):
            await ctl.tick(snap(vehicles=[car(81, t)], wallbox={**PLUGGED, "session_wh": 1200}), now=t)
        assert events.count("charge_target") == 1

    run(main())


def test_rule_state_without_the_controller():
    st = ControlState(plugged_since=0)
    assert car_rule(car(50, 1), {"car_target_soc": 100, "car_min_soc": 0}, st) is None
    assert car_rule(car(10, 1), {"car_target_soc": 100, "car_min_soc": 20}, st) == "min"
    # minimum switched off while active
    assert car_rule(car(10, 1), {"car_target_soc": 100, "car_min_soc": 0}, st) is None


def test_settings_validation(tmp_path):
    d = defaults(Config(data_dir=str(tmp_path), simulation=False))["charging"]
    assert d["car_target_soc"] == 100 and d["car_min_soc"] == 0
    check_charging({**d, "car_target_soc": 80, "car_min_soc": 30}, d)
    with pytest.raises(Invalid):
        check_charging({**d, "car_target_soc": 50, "car_min_soc": 60}, d)
    with pytest.raises(Invalid):
        check_charging({**d, "car_target_soc": 10}, d)
    with pytest.raises(Invalid):
        check_charging({**d, "car_min_soc": 95}, d)


def test_replug_during_a_long_outage_is_decided_afresh():
    async def main():
        ctl = controller({**CONF, "mode": "now"})
        await reach(ctl, 80, 0)
        assert ctl.wallbox.writes[-1] == 0
        await ctl.tick(snap(wallbox=None), now=20)  # short dropout: the target holds
        await ctl.tick(snap(vehicles=[car(80, 10, at_wallbox=False)]), now=30)
        assert ctl.wallbox.writes[-1] == 0
        for t in (40, 100, 200):
            await ctl.tick(snap(wallbox=None), now=t)
        # back after more than two minutes: maybe another car, the old value no longer counts
        await ctl.tick(snap(vehicles=[car(80, 10, at_wallbox=False)]), now=1000)
        assert ctl.wallbox.writes[-1] == 16 and ctl.state.car["valid"] is False

    run(main())


def test_new_charger_session_forgets_the_target():
    async def main():
        ctl = controller({**CONF, "mode": "now"})
        await reach(ctl, 80, 10)
        assert ctl.wallbox.writes[-1] == 0
        # the session counter starts again: a re-plug between two polls
        await ctl.tick(snap(vehicles=[car(80, 10, at_wallbox=False)], wallbox={**PLUGGED, "session_wh": 0}), now=1000)
        assert ctl.wallbox.writes[-1] == 16

    run(main())


def test_test_or_disabled_forgets_the_car():
    async def main():
        ctl = controller({**CONF, "mode": "now"})
        await ctl.tick(snap(vehicles=[car(80, 10)]), now=10)
        ctl.wallbox.writes_allowed = False
        await ctl.tick(snap(vehicles=[car(80, 10)]), now=20)
        assert ctl.state.car_target_reached is None and ctl.state.plugged_since is None

    run(main())


def test_unmarked_only_car_never_pauses_a_guest_car():
    async def main():
        ctl = controller({**CONF, "mode": "now"})
        # the adapter car is parked and awake but not marked: another car charges
        await ctl.tick(snap(vehicles=[car(85, 10, at_wallbox=False)]), now=10)
        assert ctl.wallbox.writes[-1] == 16 and ctl.state.car["rule"] is None
        # the minimum only raises the current, so the only car counts for it
        ctl2 = controller(dict(CONF))
        await ctl2.tick(snap(vehicles=[car(10, 10, at_wallbox=False)]), now=10)
        assert ctl2.wallbox.writes[-1] == 16 and ctl2.state.car["rule"] == "min"

    run(main())


def test_future_time_and_nonsense_values_do_not_count():
    assert not car_soc_valid(car(50, 5000), plugged_since=1000, now=1000)
    assert not car_soc_valid(car(float("nan"), 1000), plugged_since=1000, now=1000)
    assert not car_soc_valid(car(150, 1000), plugged_since=1000, now=1000)
    assert not car_soc_valid(car(True, 1000), plugged_since=1000, now=1000)
    assert car_soc_valid(car(50, 1050), plugged_since=1000, now=1000)


def test_minimum_hysteresis():
    st = ControlState(plugged_since=0)
    conf = {"car_target_soc": 100, "car_min_soc": 30}
    assert car_rule(car(29, 1), conf, st) == "min"
    assert car_rule(car(30, 2), conf, st) is None
    assert car_rule(car(29, 3), conf, st) is None  # within the band
    assert car_rule(car(27, 4), conf, st) == "min"


def test_target_event_names_the_slow_charging_in_safety_mode():
    messages = []

    async def emit(level, category, message, device=None):
        messages.append(message)

    async def main():
        conf = {**CONF, "mode": "now", "fallback_verified": False}
        ctl = ChargeController(lambda: conf, emit=emit)
        ctl.wallbox = FakeWallbox()
        await reach(ctl, 81, 10)
        assert "langsam weiter" in messages[-1] and "pausiert" not in messages[-1]

    run(main())


def test_awake_car_in_the_driveway_is_not_taken_for_the_charging_one():
    async def main():
        ctl = controller({**CONF, "mode": "now"})
        # marked (the wallbox charges, its adapter is the only awake one) but its battery does
        # not rise: another car charges, this one only preconditions
        for i, t in enumerate((10, 20, 30, 40)):
            await ctl.tick(snap(vehicles=[car(85 - i * 0.5, t)], wallbox={**PLUGGED, "session_wh": 1000 + i * 200}), now=t)
        assert ctl.wallbox.writes[-1] == 16 and ctl.state.car_marked is None

    run(main())


def test_battery_rising_without_wallbox_energy_proves_nothing():
    async def main():
        ctl = controller({**CONF, "mode": "now"})
        await ctl.tick(snap(vehicles=[car(79, 10)], wallbox={**PLUGGED, "session_wh": 1000}), now=10)
        await ctl.tick(snap(vehicles=[car(81, 20)], wallbox={**PLUGGED, "session_wh": 1000}), now=20)
        assert ctl.wallbox.writes[-1] == 16

    run(main())


def test_another_car_marked_withdraws_the_proof():
    st = ControlState(plugged_since=0, session_wh=0)
    conf = {"car_target_soc": 90, "car_min_soc": 0}
    car_rule(car(70, 1), conf, st)
    st.session_wh = 100
    car_rule(car(71, 2), conf, st)
    assert st.car_marked is None  # 1 % may be an estimate's jitter
    car_rule(car(72, 3), conf, st)
    assert st.car_marked == "car"
    other = {**car(95, 3), "id": "other"}
    assert car_rule(other, conf, st) is None and st.car_marked is None


def test_minimum_stops_without_a_valid_value():
    st = ControlState(plugged_since=0)
    conf = {"car_target_soc": 100, "car_min_soc": 30}
    assert car_rule(car(10, 1), conf, st) == "min"
    assert car_rule(None, conf, st) is None  # several cars, none recognised: the mode decides


def test_a_failing_event_does_not_cost_the_write():
    async def emit(level, category, message, device=None):
        raise RuntimeError("database gone")

    async def main():
        conf = {**CONF, "mode": "now"}
        ctl = ChargeController(lambda: conf, emit=emit)
        ctl.wallbox = FakeWallbox()
        await reach(ctl, 80, 10)
        assert ctl.wallbox.writes[-1] == 0

    run(main())
