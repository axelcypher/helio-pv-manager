"""Whatever happens to the recording (pauses, crashes, restarts, outages of hours), the booked
energy is what the meters counted: nothing twice, nothing lost."""

import math
import random
import time
from zoneinfo import ZoneInfo

import pytest

from helio.config import Config
from helio.db import Database
from helio.engine import Engine
from helio.settings import Settings
from helio.timeutil import day_bounds

BERLIN = ZoneInfo("Europe/Berlin")
HOUR = 3600
CAPACITY = 10_000.0
FIELDS = ("pv_wh", "import_wh", "export_wh", "bat_charge_wh", "bat_discharge_wh", "load_wh")


def wave(mean, swing, hours):
    """(power, energy since the start): a wave that is always positive and never a round number."""
    p = 2 * math.pi / (hours * HOUR)
    return lambda t: mean + swing * math.sin(p * t), lambda t: (mean * t + swing / p * (1 - math.cos(p * t))) / 3600


PV, PV_WH = wave(3000, 1900, 5.3)  # the string inverter; the hybrid's panels give HYBRID times as much
HYBRID = 0.6
IMPORT, IMPORT_WH = wave(900, 700, 1.7)
EXPORT, EXPORT_WH = wave(1100, 600, 2.9)
CHARGE, CHARGE_WH = wave(350, 250, 3.1)  # never more than the hybrid's panels give
DISCHARGE, DISCHARGE_WH = wave(400, 300, 2.3)


class Plant:
    """A string inverter ("roof") and a hybrid with the battery behind it, as in the readme: power
    and counters at any time, whether Helio looks or not."""

    def __init__(self, start):
        self.start = start

    def energy(self, ts):
        """What really flowed since the start."""
        t = ts - self.start
        e = {"pv_wh": PV_WH(t) * (1 + HYBRID), "import_wh": IMPORT_WH(t), "export_wh": EXPORT_WH(t), "net_wh": DISCHARGE_WH(t) - CHARGE_WH(t)}
        return {**e, "load_wh": e["pv_wh"] + e["import_wh"] + e["net_wh"] - e["export_wh"]}

    def counters(self, ts):
        """Whole Wh, as the devices report them."""
        roof, e = PV_WH(ts - self.start), self.energy(ts)
        return {"inv_total:roof": 8_000_000 + int(roof), "inv_ac_total:hybrid": 5_000_000 + int(roof * HYBRID + e["net_wh"]),
                "grid_import_total_wh": 3_000_000 + int(e["import_wh"]), "grid_export_total_wh": 9_000_000 + int(e["export_wh"])}

    def snap(self, ts):
        t = ts - self.start
        roof, hybrid, imp, exp, charge, discharge = PV(t), PV(t) * HYBRID, IMPORT(t), EXPORT(t), CHARGE(t), DISCHARGE(t)
        return {"pv_w": roof + hybrid, "import_w": imp, "export_w": exp, "bat_charge_w": charge, "bat_discharge_w": discharge,
                "load_w": roof + hybrid + discharge - charge + imp - exp, "load_from_ac": True, "ev_w": 0.0,
                "soc": 70 - self.energy(ts)["net_wh"] / CAPACITY * 100, "counters": self.counters(ts),
                "inverters": {"roof": {"online": True, "power_w": roof}, "hybrid": {"online": True, "power_w": hybrid}}}


class Recording:
    """The engine's bookkeeping: its rounds, and what a stop, a crash and the next start do."""

    def __init__(self, tmp_path, monkeypatch):
        self.now = 0.0
        monkeypatch.setattr(time, "time", lambda: self.now)
        self.cfg = Config(data_dir=str(tmp_path), simulation=False, fetch_prices=False, fetch_weather=False, timezone="Europe/Berlin")
        self.db = Database(":memory:")
        self.engine = None

    def round(self, now, snap):
        self.now = now
        if self.engine is None:
            settings = Settings(self.db, self.cfg)
            settings.set("site", {"battery_kwh": CAPACITY / 1000})
            self.engine = Engine(self.cfg, self.db, settings)
            self.engine._restore_bucket()
        self.engine._book_round(now, snap)

    def stop(self):
        self.engine._final_writes()
        self.engine = None

    def crash(self):
        self.engine = None

    def booked(self, first=0, last=2**40):
        row = self.db.one(f"SELECT {', '.join(f'SUM({f}) AS {f}' for f in FIELDS)} FROM samples WHERE ts >= ? AND ts < ?", (first, last))
        return {**row, "net_wh": row["bat_discharge_wh"] - row["bat_charge_wh"]}


@pytest.fixture
def recording(tmp_path, monkeypatch):
    return Recording(tmp_path, monkeypatch)


@pytest.mark.parametrize("seed", range(8))
def test_the_booked_energy_is_what_the_meters_counted(recording, seed):
    """Two days around the end of summer time, read every 5 to 28 seconds, with a pause, an outage
    of hours, a restart or a crash now and then."""
    rng = random.Random(seed)
    start = day_bounds("2026-10-24", BERLIN)[0] + rng.uniform(0, 3000)
    plant, now, outages = Plant(start), start, 0
    recording.round(now, plant.snap(now))
    while now < start + 44 * HOUR:
        now += rng.uniform(5, 28)
        if rng.random() < 0.004:
            # within two neighbouring intervals, or longer than a whole one
            pause = rng.choice((rng.uniform(1, 290), rng.uniform(1, 290), rng.uniform(601, 6 * HOUR)))
            rng.choice((recording.stop, recording.crash, lambda: None))()
            now += pause
            outages += pause > 600
        recording.round(now, plant.snap(now))
    now += 5
    recording.round(now, plant.snap(now))
    recording.stop()

    assert outages > 3
    booked, expected = recording.booked(), plant.energy(now)
    # the devices count whole Wh: a few Wh in 200 kWh
    assert {k: booked[k] for k in expected} == {k: pytest.approx(v, abs=12) for k, v in expected.items()}
    # every interval has its row, and the days are the sums of their rows
    rows = recording.db.one("SELECT COUNT(*) AS n, MIN(ts) AS first, MAX(ts) AS last FROM samples")
    assert (rows["first"], rows["last"]) == (start // 300 * 300, now // 300 * 300)
    assert rows["n"] == (rows["last"] - rows["first"]) // 300 + 1
    days = {r["day"]: r for r in recording.db.query("SELECT * FROM daily")}
    assert sorted(days) == ["2026-10-24", "2026-10-25"]
    for day, row in days.items():
        assert {f: row[f] for f in FIELDS} == pytest.approx({f: recording.booked(*day_bounds(day, BERLIN))[f] for f in FIELDS})


def feed(recording, plant, first, last, step=10):
    ts = first
    while ts < last:
        recording.round(ts, plant.snap(ts))
        ts += step


NOON = day_bounds("2026-06-10", BERLIN)[0] + 12 * HOUR


def test_an_estimate_survives_a_crash_right_after_it_without_being_booked_again(recording):
    """The rows are written, the note that the gap is still open is not deleted yet."""
    plant = Plant(NOON)
    feed(recording, plant, NOON, NOON + 600)
    still_open = {}
    observe = recording.engine.accumulator.gaps._save_pending

    def remember():
        observe()
        still_open.update(recording.db.one("SELECT key, value FROM meta WHERE key='gap_pending:live'"))

    recording.engine.accumulator.gaps._save_pending = remember
    feed(recording, plant, NOON + 3 * HOUR, NOON + 3 * HOUR + 600)
    booked = recording.booked()
    recording.db.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (still_open["key"], still_open["value"]))
    recording.crash()
    feed(recording, plant, NOON + 3 * HOUR + 600, NOON + 3 * HOUR + 1200)
    recording.stop()
    assert booked["import_wh"] > 1000 and recording.db.one("SELECT COUNT(*) AS n FROM gaps")["n"] == 1
    assert recording.booked()["import_wh"] == pytest.approx(plant.energy(NOON + 3 * HOUR + 1190)["import_wh"], abs=3)
    assert not recording.db.one("SELECT value FROM meta WHERE key='gap_pending:live'")


@pytest.mark.parametrize("restarted_before", [False, True], ids=["first run", "right after a restart"])
def test_a_crash_between_a_closed_row_and_its_hand_over_books_nothing_twice(recording, restarted_before):
    """The row is written, but the hand-over entry still says that these five minutes are open."""
    plant = Plant(NOON)
    feed(recording, plant, NOON, NOON + 700)
    if restarted_before:
        recording.stop()  # the first minutes are in a row already, the next run adds to it
    feed(recording, plant, NOON + 720, NOON + 900)
    key = recording.engine._bucket_key
    still_open = recording.db.one("SELECT value FROM runtime WHERE key=?", (key,))["value"]
    recording.round(NOON + 900, plant.snap(NOON + 900))
    assert recording.db.one("SELECT 1 AS x FROM samples WHERE ts=?", (NOON + 600,))
    recording.db.execute("UPDATE runtime SET value=? WHERE key=?", (still_open, key))
    recording.crash()
    feed(recording, plant, NOON + 930, NOON + 1500)
    recording.stop()
    expected = plant.energy(NOON + 1490)
    booked = recording.booked()
    assert {k: booked[k] for k in expected} == {k: pytest.approx(v, abs=3) for k, v in expected.items()}


def test_an_import_that_arrives_during_the_estimate_wins(recording):
    plant, imported = Plant(NOON), NOON + HOUR
    feed(recording, plant, NOON, NOON + 600)
    tx = recording.db.tx

    def import_first():
        # commits after the estimate looked which rows are there, right before it writes its own
        recording.db.execute("INSERT OR IGNORE INTO samples (ts, pv_wh, source) VALUES (?, 123, 'import')", (imported,))
        return tx()

    recording.db.tx = import_first
    feed(recording, plant, NOON + 3 * HOUR, NOON + 3 * HOUR + 10)
    rows = {r["ts"]: (r["source"], r["pv_wh"]) for r in recording.db.query("SELECT * FROM samples WHERE ts BETWEEN ? AND ?", (imported - 300, imported + 300))}
    assert rows[imported] == ("import", 123)
    assert [rows[imported + d][0] for d in (-300, 300)] == ["estimate"] * 2


def test_the_car_never_counts_more_than_the_house_nor_more_sun_than_there_was(recording):
    """Its power comes from the wallbox, the consumption from other devices: they never fit exactly."""
    plant = Plant(NOON)
    snap = plant.snap
    plant.snap = lambda ts: {**snap(ts), "ev_w": snap(ts)["load_w"] * (1.2 if ts // 300 % 2 else 0.7)}
    feed(recording, plant, NOON, NOON + 3 * HOUR)
    recording.stop()
    rows = recording.db.query("SELECT * FROM samples")
    assert {round(r["ev_wh"] / r["load_wh"], 1) for r in rows} == {0.7, 1.0}
    for r in rows:
        assert 0 <= r["ev_pv_wh"] <= r["pv_wh"] and 0 <= r["ev_bat_wh"] <= r["bat_discharge_wh"]
        assert r["ev_pv_wh"] + r["ev_bat_wh"] <= r["ev_wh"] + 0.02


@pytest.mark.parametrize("new_reading", [0, 40_000_000], ids=["starts at zero", "used before"])
@pytest.mark.parametrize("counter, field", [("grid_import_total_wh", "import_wh"), ("inv_total:roof", "pv_wh")], ids=["meter", "inverter"])
def test_a_replaced_device_never_books_its_reading_as_energy(recording, counter, field, new_reading):
    plant = Plant(NOON)
    feed(recording, plant, NOON, NOON + 1000)
    counters = plant.counters
    old = counters(NOON + 1000)[counter]
    plant.counters = lambda ts: {**counters(ts), counter: counters(ts)[counter] - old + new_reading}
    feed(recording, plant, NOON + 1000, NOON + 2000)
    recording.stop()
    # the interval of the change is integrated from the power, the others come from the counters
    assert recording.booked()[field] == pytest.approx(plant.energy(NOON + 1990)[field], abs=5)


@pytest.mark.parametrize("new_reading", [0, 40_000_000], ids=["starts at zero", "used before"])
def test_a_meter_replaced_during_an_outage_leaves_the_outage_empty(recording, new_reading):
    """What flowed is unknown then: nothing is estimated, and nothing of it lands on the next row."""
    plant = Plant(NOON)
    feed(recording, plant, NOON, NOON + 600)
    counters = plant.counters
    old = counters(NOON + 3 * HOUR)["grid_import_total_wh"]
    plant.counters = lambda ts: {**counters(ts), "grid_import_total_wh": counters(ts)["grid_import_total_wh"] - old + new_reading}
    feed(recording, plant, NOON + 3 * HOUR, NOON + 3 * HOUR + 600)
    [gap] = recording.engine.accumulator.gaps.filled
    recording.stop()
    assert gap["rows"] == 0 and "Stromzähler" in gap["reason"]
    a, b, c, d = (plant.energy(t)["import_wh"] for t in (NOON, NOON + 590, NOON + 3 * HOUR, NOON + 3 * HOUR + 590))
    assert recording.booked()["import_wh"] == pytest.approx(b - a + d - c, abs=5)


@pytest.mark.parametrize("days, filled", [(6.9, True), (7.1, False)])
def test_only_outages_up_to_a_week_are_estimated(recording, days, filled):
    plant, end = Plant(NOON), NOON + days * 24 * HOUR
    feed(recording, plant, NOON, NOON + 600)
    feed(recording, plant, end, end + 600)
    [gap] = recording.engine.accumulator.gaps.filled
    recording.stop()
    assert (gap["rows"] > 0) == filled and ("reason" in gap) == (not filled)
    a, b, c, d = (plant.energy(t)["import_wh"] for t in (NOON, NOON + 590, end, end + 590))
    assert recording.booked()["import_wh"] == pytest.approx(d - a if filled else b - a + d - c, abs=5)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="BUG HP-12: eine Schätzung lässt aus, was eine Batterie mit eigenem Wechselrichter abgab oder aufnahm")
def test_a_battery_with_its_own_inverter_counts_in_an_estimate(recording):
    """A Sunny Boy Storage beside the PV inverter: at night it carries the house for three hours."""
    start = day_bounds("2026-06-10", BERLIN)[0] + HOUR

    def snap(ts):
        t = ts - start
        return {"pv_w": 0.0, "import_w": 100.0, "export_w": 0.0, "bat_charge_w": 0.0, "bat_discharge_w": 400.0, "load_w": 500.0, "ev_w": 0.0,
                "soc": 80 - 400 * t / 3600 / CAPACITY * 100, "inverters": {"roof": {"online": True, "power_w": 0.0}},
                "counters": {"inv_total:roof": 8_000_000, "grid_import_total_wh": 3_000_000 + 100 * t / 3600, "grid_export_total_wh": 9_000_000,
                             "bat_charge_total_wh": 700_000, "bat_discharge_total_wh": 600_000 + 400 * t / 3600}}

    for first in (start, start + 3 * HOUR):
        for ts in range(first, first + 600, 10):
            recording.round(ts, snap(ts))
    recording.stop()
    hours = (3 * HOUR + 590) / 3600
    booked = recording.booked()
    assert booked["import_wh"] == pytest.approx(100 * hours, abs=2)
    assert (booked["load_wh"], booked["net_wh"]) == (pytest.approx(500 * hours, abs=5), pytest.approx(400 * hours, abs=5))
