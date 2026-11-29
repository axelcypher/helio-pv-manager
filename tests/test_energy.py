from zoneinfo import ZoneInfo

from helio.db import Database
from helio.energy import Accumulator, split_ev

TZ = ZoneInfo("Europe/Berlin")


def test_split_ev():
    assert split_ev(pv_wh=1000, load_wh=1500, ev_wh=1000, bat_discharge_wh=200) == (500, 200)
    assert split_ev(pv_wh=0, load_wh=1000, ev_wh=600, bat_discharge_wh=0) == (0, 0)


def test_accumulator_books_five_minute_rows_and_days():
    db = Database(":memory:")
    acc = Accumulator(db, TZ)
    t0 = 1_800_000_000 - 1_800_000_000 % 300
    counters = {"grid_import_total_wh": 1000.0, "grid_export_total_wh": 5000.0, "bat_charge_total_wh": 0.0, "bat_discharge_total_wh": 0.0, "inv_total:a": 100.0}
    closed = None
    for i in range(0, 61):  # 5 s steps over one bucket into the next
        ts = t0 + i * 5
        c = dict(counters)
        c["grid_export_total_wh"] += i * 5 * 2000 / 3600
        c["inv_total:a"] += i * 5 * 3000 / 3600
        s = {"pv_w": 3000, "load_w": 1000, "import_w": 0, "export_w": 2000, "bat_charge_w": 0, "bat_discharge_w": 0, "ev_w": 0, "soc": 50, "inverters": {"a": {"power_w": 3000}}, "counters": c}
        closed = acc.add(ts, s) or closed
    assert closed is not None
    # the first bucket holds 295 s of data (first to last sample)
    assert abs(closed["pv_wh"] - 3000 * 295 / 3600) < 1
    assert abs(closed["export_wh"] - 2000 * 295 / 3600) < 1
    assert abs(closed["load_wh"] - 1000 * 295 / 3600) < 1
    day = db.query("SELECT * FROM daily")
    assert len(day) == 1 and abs(day[0]["pv_wh"] - 245.8) < 1
    assert db.one("SELECT energy_wh FROM inverter_daily")["energy_wh"] > 245


def test_day_counters_lift_generation_never_lower():
    from helio.energy import apply_day_counters
    db = Database(":memory:")
    db.execute("INSERT INTO daily (day, pv_wh, bat_discharge_wh, source) VALUES ('2026-11-28', 300, 1000, 'live')")
    db.execute("INSERT INTO inverter_daily (day, device, energy_wh, source) VALUES ('2026-11-28', 'sb30', 100, 'live')")
    db.execute("INSERT INTO inverter_daily (day, device, energy_wh, source) VALUES ('2026-11-28', 'stp', 200, 'live')")
    # started in the evening: the inverters know the whole day, the app only its last hours
    assert apply_day_counters(db, "2026-11-28", {"sb30": (5500, False), "stp": (10300, True), "off": (None, False)})
    inv = {r["device"]: r["energy_wh"] for r in db.query("SELECT device, energy_wh FROM inverter_daily")}
    # hybrid: its AC day counter includes battery output from before the start, not used
    assert inv == {"sb30": 5500, "stp": 200}
    assert db.one("SELECT pv_wh FROM daily")["pv_wh"] == 5700
    # lower counters (e.g. reset) never reduce what was booked
    assert not apply_day_counters(db, "2026-11-28", {"sb30": (10, False)})
    assert db.one("SELECT pv_wh FROM daily")["pv_wh"] == 5700
    # at night a hybrid's counter (battery output only) never shows up as generation
    assert not apply_day_counters(db, "2026-11-28", {"stp": (900, True)})
