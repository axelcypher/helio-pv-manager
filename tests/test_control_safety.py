"""The charging control never leaves its limits and always falls back to a safe state: random
situations, lost readings and writes, a clock that jumps, shutdown, and aborted write tests."""

import asyncio
import random
from types import SimpleNamespace

import pytest

import helio.controller as controller
from helio.cluster import NotLeader
from helio.config import Config
from helio.controller import ChargeController, surplus_for_car
from helio.settings import defaults

CONF = {**defaults(Config())["charging"], "fallback_verified": True, "timeout_safe": True, "storage_control": False}
SUN = 7000  # surplus for 10 A on three phases (690 W per ampere)
CLOUD = 2000  # below the 4140 W for 6 A


class FakeWallbox:
    """Takes a limit like the charger does: what was written is what it reports."""

    writes_allowed = True

    def __init__(self):
        self.writes, self.timeouts = [], []
        self.limit, self.timeout = 16.0, 60
        self.plugged = True
        self.fail = 0  # this many of the next writes fail
        self.closed = 0
        self.on_poll = None

    async def _write(self, log, value):
        if self.fail:
            self.fail -= 1
            raise OSError("Verbindung weg")
        log.append(value)

    async def set_current_limit(self, amps):
        await self._write(self.writes, amps)
        self.limit = amps

    async def set_comm_timeout(self, seconds):
        await self._write(self.timeouts, seconds)
        self.timeout = seconds

    async def poll(self):
        if self.on_poll:
            await self.on_poll()
        return self.values()

    def values(self):
        charging = self.plugged and self.limit >= 6
        return {
            "plugged": self.plugged, "charging": charging, "current_limit_a": self.limit, "comm_timeout_s": self.timeout,
            "power_w": self.limit * 690 if charging else 0, "state": "C2" if charging else "C1", "session_wh": None,
        }

    def close(self):
        self.closed += 1


class FakeStorage:
    writes_allowed = True
    conf = {"host": "192.0.2.17", "port": 502, "unit": 3}

    def __init__(self):
        self.writes, self.fail = [], 0
        self.conn = self

    async def write(self, address, values):
        if self.fail:
            self.fail -= 1
            raise OSError("Verbindung weg")
        self.writes.append((address, values))

    def close(self):
        pass


def make(conf=CONF, db=None, storage=None):
    ctl = ChargeController(lambda: dict(conf), db=db)
    ctl.wallbox, ctl.storage = FakeWallbox(), storage
    return ctl, ctl.wallbox


def snap(wb, surplus, reachable=True, **kw):
    """`surplus` is what PV yields beyond the house; the car draws what its limit allows."""
    values = wb.values() if reachable else None
    ev = values["power_w"] if values else 0.0
    return {"pv_w": 500.0 + surplus, "load_w": 500.0 + ev, "ev_w": ev, "soc": 95, "bat_charge_w": 0.0, "bat_discharge_w": 0.0, "wallbox": values, **kw}


def ticks(ctl, wb, steps):
    """Runs (time, surplus[, reachable]) steps; returns the limit in force after each one."""

    async def go():
        out = []
        for now, surplus, *reachable in steps:
            await ctl.tick(snap(wb, surplus, *reachable), now=float(now))
            out.append(wb.limit)
        return out

    return asyncio.run(go())


@pytest.fixture
def no_wait(monkeypatch):
    """Sleeping in the controller moves its clock instead of waiting."""
    clock = SimpleNamespace(now=1_800_000_000.0)
    real_sleep = asyncio.sleep

    async def sleep(seconds):
        clock.now += seconds
        await real_sleep(0)

    monkeypatch.setattr(controller, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(controller.asyncio, "sleep", sleep)
    return clock


# --- limits -----------------------------------------------------------------------------
@pytest.mark.parametrize("pause_ok", [True, False])
@pytest.mark.parametrize("mode", ["off", "pv", "minpv", "now"])
def test_every_written_current_stays_within_the_limits(mode, pause_ok):
    """Whatever the devices report and however often they drop out: 0 A (a pause, only when
    allowed) or a current between minimum and maximum, the fallback current without a car,
    and nothing at all while the wallbox does not answer."""
    rng = random.Random(f"{mode}-{pause_ok}")
    conf = {**CONF, "mode": mode, "min_a": 8, "max_a": 13, "fallback_a": 10, "fallback_verified": pause_ok, "battery_for_car": True, "car_target_soc": 80, "car_min_soc": 30}
    ctl, wb = make(conf)
    seen = set()

    async def go():
        now = 1_800_000_000.0
        for _ in range(1500):
            now += rng.choice((5, 5, 5, 35, 400))
            if rng.random() < 0.05:
                wb.plugged = not wb.plugged
            wb.fail = rng.random() < 0.05
            reachable = rng.random() > 0.1
            car = {"id": "car", "soc": rng.choice((None, 10, 29, 55, 80, 100)), "soc_time": now, "at_wallbox": rng.random() < 0.5}
            before = len(wb.writes)
            await ctl.tick(
                snap(wb, rng.uniform(-9000, 25000), reachable, soc=rng.choice((None, 0, 49, 51, 79, 100)), vehicles=[car]), now=now)
            written = wb.writes[before:]
            assert len(written) <= (1 if reachable else 0)
            for amps in written:
                if not wb.plugged:
                    assert amps == 10
                else:
                    assert 8 <= amps <= 13 or (amps == 0 and pause_ok)
                    seen.add(amps)

    asyncio.run(go())
    # the sweep did reach the edges it is about
    if pause_ok:
        assert 0 in seen
    if mode in ("pv", "minpv"):
        assert {8, 13} <= seen


def test_neither_clouds_nor_sunny_gaps_add_up():
    """Each one is timed from its own beginning: 120 s of sun to start, 300 s without it to stop."""
    ctl, wb = make()
    assert set(ticks(ctl, wb, [(i * 5, SUN if i % 40 < 20 else CLOUD) for i in range(240)])) == {0}  # 100 s of each
    ticks(ctl, wb, [(1200, SUN), (1325, SUN)])
    assert set(ticks(ctl, wb, [(1330 + i * 5, SUN if i % 50 < 10 else CLOUD) for i in range(240)])) == {10, 6}  # 50 s and 200 s


def test_surplus_counts_the_battery_only_when_its_state_is_known():
    conf = {**CONF, "battery_for_car": True, "battery_min_soc": 50}
    base = {"pv_w": 6000.0, "load_w": 1000.0, "ev_w": 0.0}
    assert surplus_for_car({**base, "soc": 90}, conf) == 5000 + conf["bat_max_discharge_w"]
    assert surplus_for_car({**base, "soc": None}, conf) == 5000
    # a car that draws more than the balance shows never turns into a negative house load
    assert surplus_for_car({**base, "ev_w": 4000.0, "soc": None}, conf) == 6000


@pytest.mark.parametrize("change, hold", [
    ({}, True),
    ({"ev_w": 0.0}, False),  # no car charging
    ({"pv_w": 6000.0}, False),  # PV covers everything: the battery does not discharge
    ({"storage": None}, False),  # battery not readable
    ({"battery_for_car": True}, False),  # allowed, state of charge above the limit
    ({"battery_for_car": True, "soc": 50}, True),  # allowed, but down at the limit
    ({"storage_control": False}, False),
])
def test_battery_is_held_only_when_it_would_feed_the_car(change, hold):
    conf = {**CONF, "mode": "now", "storage_control": True, "battery_min_soc": 50}
    conf.update({k: v for k, v in change.items() if k in conf})
    ctl, wb = make(conf, storage=FakeStorage())
    s = snap(wb, 0, pv_w=0.0, load_w=5000.0, ev_w=4000.0, soc=90, storage={"discharge_w": 0})
    s.update({k: v for k, v in change.items() if k not in conf})
    asyncio.run(ctl.tick(s, now=1.0))
    assert ctl.state.storage_hold is hold
    # set to 0 W under external control, or not touched at all
    assert ctl.storage.writes == ([(40149, [0, 0]), (40151, [0, 802])] if hold else [])


@pytest.mark.parametrize("conf, sun", [
    ({"battery_for_car": True, "battery_min_soc": 60, "battery_priority_soc": 50}, 2000),
    ({"battery_for_car": False, "battery_priority_soc": 61}, 5000),
], ids=["battery feeds the car", "battery first"])
def test_one_percent_of_the_battery_does_not_restart_the_charge(conf, sun):
    """The battery sinks to its threshold and the charge ends; then the sun refills one percent."""
    ctl, wb = make({**CONF, **conf})
    limits = []
    now = 0
    for soc, seconds in ((80, 300), (60, 600), (61, 300)):
        for now in range(now, now + seconds, 5):
            asyncio.run(ctl.tick(snap(wb, sun, soc=soc), now=float(now)))
        limits.append(wb.limit)
    assert limits[0] >= 6
    assert limits[1:] == [0, 0]


def test_a_full_battery_always_allows_the_next_charge():
    """Limits near 100 % must not keep a plugged car waiting forever."""
    ctl, wb = make({**CONF, "battery_priority_soc": 98})
    limits = []
    now = 0
    for soc, seconds in ((100, 300), (97, 600), (99, 300), (100, 300)):
        for now in range(now, now + seconds, 5):
            asyncio.run(ctl.tick(snap(wb, 5000, soc=soc), now=float(now)))
        limits.append(wb.limit)
    assert [amps >= 6 for amps in limits] == [True, False, False, True]


def test_the_minimum_ends_when_the_adapter_of_the_car_falls_silent():
    """Night, mode "only PV": below 30 % the car charges from the grid. The adapter dies at 24 %."""
    ctl, wb = make({**CONF, "car_min_soc": 30})

    def run(first, seconds, soc, measured):
        for i in range(first, first + seconds, 5):
            car = {"id": "car", "name": "Auto", "soc": soc, "soc_time": float(measured or i), "at_wallbox": True, "online": measured is None}
            asyncio.run(ctl.tick(snap(wb, -500, vehicles=[car]), now=float(i)))

    run(1_000_000, 600, 24, None)
    assert wb.limit == 16
    run(1_000_600, 7200, 24, 1_000_595)  # two hours later still the same reading
    assert wb.limit == 0


# --- lost readings and writes -------------------------------------------------------------
def test_a_lost_poll_in_steady_sun_does_not_interrupt_the_charge():
    ctl, wb = make()
    limits = ticks(ctl, wb, [(0, SUN), (125, SUN), (130, SUN, False), (135, SUN), (140, SUN)])
    assert limits == [0, 10, 10, 10, 10]


@pytest.mark.parametrize("lost", ["read", "write"])
def test_a_lost_poll_after_a_cloud_does_not_interrupt_the_charge(lost):
    ctl, wb = make()
    assert ticks(ctl, wb, [(0, SUN), (125, SUN), (130, CLOUD), (135, SUN)]) == [0, 10, 6, 10]
    if lost == "write":
        wb.fail = 1
    ticks(ctl, wb, [(140, SUN + 1000, lost != "read")])
    # the sun shines all the time: no new start delay
    assert ticks(ctl, wb, [(145, SUN)]) == [10]


def test_a_lost_poll_does_not_cut_the_stop_delay_short():
    ctl, wb = make()
    # the cloud began at 130 s, the stop delay is 300 s
    assert ticks(ctl, wb, [(0, SUN), (125, SUN), (130, CLOUD), (135, CLOUD, False), (140, CLOUD)])[-1] == 6


def test_a_failed_write_is_repeated_in_the_next_round():
    ctl, wb = make({**CONF, "mode": "now"})
    ticks(ctl, wb, [(0, 0)])
    assert wb.writes == [16] and wb.timeouts == [120]
    ctl.get_conf = lambda: {**CONF, "mode": "minpv"}
    wb.fail = 1
    ticks(ctl, wb, [(5, 0)])
    assert ctl.state.phase == "fallback" and "Schreiben fehlgeschlagen" in ctl.state.reason
    ticks(ctl, wb, [(10, 0)])
    # the timeout as well: after a broken connection the charger may have restarted
    assert wb.writes == [16, 6] and wb.timeouts == [120, 120] and ctl.state.phase == "charging"


def test_a_charger_that_keeps_its_own_timeout_is_not_rewritten_all_the_time():
    """It reports 60 s whatever the app writes: a few tries, and one more after every outage."""
    ctl, wb = make({**CONF, "mode": "now"})

    async def ignored(seconds):
        wb.timeouts.append(seconds)

    wb.set_comm_timeout = ignored
    ticks(ctl, wb, [(i * 5, 0) for i in range(100)])
    tries = len(wb.timeouts)
    assert 1 <= tries <= 3
    ticks(ctl, wb, [(500, 0, False), *((505 + i * 5, 0) for i in range(100))])
    assert len(wb.timeouts) == tries + 1


def test_a_wallbox_that_refuses_every_write_is_reported():
    told = []

    async def emit(level, category, message, **_):
        told.append((level, category))

    ctl, wb = make()
    ctl.emit = emit
    assert ticks(ctl, wb, [(0, SUN), (125, SUN)]) == [0, 10]
    wb.fail = 10**6
    # the sun is gone, the car keeps drawing 6.9 kW from the grid for an hour
    assert ticks(ctl, wb, [(130 + i * 5, 0) for i in range(720)])[-1] == 10
    assert ctl.state.phase == "fallback"
    assert told == [("warning", "control_fallback")]
    # it takes them again: told once, and the pause arrives
    wb.fail = 0
    assert ticks(ctl, wb, [(3730 + i * 5, 0) for i in range(5)])[-1] == 0
    assert told == [("warning", "control_fallback"), ("info", "control_fallback")]


def test_writes_blocked_by_the_cluster_are_no_fault_of_the_wallbox():
    told = []

    async def emit(level, category, message, **_):
        told.append(category)

    async def blocked(value):
        raise OSError("gesperrt") from NotLeader("kein synchroner Standby")

    ctl, wb = make()
    ctl.emit = emit
    wb.set_current_limit = wb.set_comm_timeout = blocked
    ticks(ctl, wb, [(i * 5, 0) for i in range(100)])
    assert ctl.state.phase == "fallback" and not told


def test_writes_blocked_by_the_cluster_for_long_are_reported():
    """Nobody steers the wallbox then: it keeps the last limit, with or without sun."""
    told = []

    async def emit(level, category, message, **_):
        told.append((level, message))

    async def blocked(value):
        raise OSError("gesperrt") from NotLeader("kein synchroner Standby")

    ctl, wb = make()
    ctl.emit = emit
    ticks(ctl, wb, [(i * 5, SUN) for i in range(30)])
    working = wb.set_current_limit, wb.set_comm_timeout
    wb.set_current_limit = wb.set_comm_timeout = blocked
    assert ticks(ctl, wb, [(150 + i * 5, 0) for i in range(720)])[-1] == 10
    assert [level for level, _ in told] == ["warning"] and "kein synchroner Standby" in told[0][1]
    wb.set_current_limit, wb.set_comm_timeout = working
    assert ticks(ctl, wb, [(3750 + i * 5, 0) for i in range(5)])[-1] == 0
    assert [level for level, _ in told] == ["warning", "info"]


def test_a_refused_timeout_does_not_keep_the_current_from_being_written():
    ctl, wb = make()

    async def refused(seconds):
        raise OSError("Illegal data address")

    wb.set_comm_timeout = refused
    # no sun: the car must not go on with the 16 A it had without the app
    assert ticks(ctl, wb, [(i * 5, 0) for i in range(120)])[-1] == 0


# --- the clock jumps ------------------------------------------------------------------------
def test_clock_set_forward_does_not_interrupt_the_charge():
    ctl, wb = make()
    assert ticks(ctl, wb, [(0, SUN), (125, SUN), (3725, SUN), (3730, SUN)]) == [0, 10, 10, 10]
    assert wb.writes[-1] == 10  # the heartbeat was due


def test_heartbeat_goes_on_after_the_clock_was_set_back():
    ctl, wb = make({**CONF, "mode": "now"})
    ticks(ctl, wb, [(10_000, 0)])
    before = len(wb.writes)
    ticks(ctl, wb, [(6_400 + i * 5, 0) for i in range(24)])  # two minutes, heartbeat every 30 s
    assert len(wb.writes) > before


def test_stop_delay_ends_after_the_clock_was_set_back():
    ctl, wb = make()
    ticks(ctl, wb, [(10_000, SUN), (10_125, SUN), (10_130, 0)])
    assert wb.limit == 6
    # one hour back; ten minutes later the car must no longer charge from the grid
    assert ticks(ctl, wb, [(6_535 + i * 5, 0) for i in range(120)])[-1] == 0


# --- shutdown -------------------------------------------------------------------------------
def test_restore_tries_again_and_releases_the_battery(no_wait):
    ctl, wb = make({**CONF, "fallback_a": 12}, storage=FakeStorage())
    ctl._persist_hold(True)
    wb.fail, ctl.storage.fail = 2, 1
    asyncio.run(ctl.restore())
    assert wb.writes == [12] and wb.closed == 2  # a fresh connection for every new try
    assert ctl.storage.writes == [(40151, [0, 803])] and not ctl.state.storage_hold


def test_restore_gives_up_on_a_dead_wallbox_but_not_on_the_battery(no_wait):
    ctl, wb = make(storage=FakeStorage())
    ctl._persist_hold(True)
    wb.fail = 99
    asyncio.run(ctl.restore())  # no exception: the shutdown goes on
    assert wb.writes == [] and wb.fail == 99 - 3
    assert ctl.storage.writes == [(40151, [0, 803])]


@pytest.mark.parametrize("switch", ["HELIO_CONTROL", "allow_writes"])
def test_without_write_permission_nothing_is_ever_written(switch, no_wait):
    ctl, wb = make({**CONF, "mode": "now", "storage_control": True}, storage=FakeStorage())
    ctl._persist_hold(True)  # even a hold left behind
    if switch == "HELIO_CONTROL":
        ctl.enabled = False
    else:
        wb.writes_allowed = ctl.storage.writes_allowed = False

    async def go():
        await ctl.tick(snap(wb, 0, storage={"discharge_w": 500}), now=1.0)
        await ctl.restore()

    asyncio.run(go())
    assert wb.writes == [] and wb.timeouts == [] and ctl.storage.writes == []


# --- write test ("current") -------------------------------------------------------------------
@pytest.mark.parametrize("end", ["done", "read error", "shutdown"])
def test_a_write_test_ends_with_the_state_before(end, no_wait):
    """However the test ends, the limit and the timeout from before are written back, and the
    regular control writes nothing in between."""
    ctl, wb = make({**CONF, "mode": "now"})
    wb.limit, wb.timeout = 9.0, 60
    during = []

    async def go():
        running = asyncio.Event()

        async def on_poll():
            if not wb.writes or during:  # before the test, or a later look
                return
            await ctl.tick(snap(wb, 0), now=no_wait.now)
            during.extend([list(wb.writes), ctl.state.phase])
            running.set()
            if end == "read error":
                raise OSError("Verbindung weg")
            if end == "shutdown":
                await asyncio.Event().wait()

        wb.on_poll = on_poll
        ctl.start_test("current", 7, 20)
        with pytest.raises(RuntimeError):
            ctl.start_test("current", 7, 20)  # one at a time
        await running.wait()
        if end == "shutdown":
            await ctl.cancel_test()
        else:
            await ctl._test_task
        assert wb.writes == [7, 9.0] and wb.timeouts == [60]
        assert not ctl.test_running() and ctl.state.test is None
        # the regular control takes over again and does not trust what it wrote before
        await ctl.tick(snap(wb, 0), now=no_wait.now)
        assert wb.writes == [7, 9.0, 16]

    asyncio.run(asyncio.wait_for(go(), 10))
    assert during == [[7], "test"]
    assert ctl.state.history[0]["result"] == {"done": "ok", "read error": "Fehler: Verbindung weg", "shutdown": None}[end]


def test_a_write_test_without_a_first_reading_restores_what_the_app_wrote_last(no_wait):
    ctl, wb = make({**CONF, "mode": "minpv"})
    ticks(ctl, wb, [(1, 0)])
    assert wb.writes == [6]

    async def unreachable():
        raise OSError("Verbindung weg")

    async def go():
        wb.on_poll = unreachable
        ctl.start_test("current", 16, 10)
        await ctl._test_task

    asyncio.run(go())
    assert wb.writes == [6, 6]  # the 16 A of the test were never written


# --- fallback test: may the app pause the car at all? ----------------------------------------
@pytest.mark.parametrize("plugged", [True, False], ids=["car charging", "no car"])
@pytest.mark.parametrize("wakes", [True, False], ids=["ends the pause", "stays paused"])
def test_the_fallback_test_passes_only_if_the_charger_ends_a_pause_on_its_own(wakes, plugged, no_wait):
    """A charger that goes on charging after its timeout, but may stay at 0 A when it was paused:
    then a crash of the app would leave the car empty. Without a car as well, only the limit tells."""
    results = []
    ctl, wb = make()
    ctl.on_fallback_result = results.append
    wb.plugged, values = plugged, wb.values
    wb.values = lambda: {**values(), "state_text": "lädt" if values()["charging"] else "lädt nicht"}

    def silence():  # the app hangs up: the charger's timeout runs out
        if wakes:
            wb.limit = 16.0

    wb.close = silence

    async def go():
        ctl.start_test("fallback", None, 10)
        await ctl._test_task

    asyncio.run(go())
    assert [(r["fallback_verified"], r["timeout_safe"]) for r in results] == [(wakes, True)]
    assert ctl.state.history[0]["passed"] is wakes
