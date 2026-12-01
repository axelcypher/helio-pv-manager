import os
from datetime import datetime

import pytest
from zoneinfo import ZoneInfo

from helio.db import Database
from helio.energy import Accumulator, day_source
from helio.gaps import ESTIMATE, gap_totals
from helio.importer import _write

TZ = ZoneInfo("Europe/Berlin")
T0 = int(datetime(2026, 11, 29, 2, 0, tzinfo=TZ).timestamp())  # night: no PV


def snap(ts, imp_total, soc, inv_total=50_000.0, hyb_total=80_000.0):
    return {
        "pv_w": 0, "load_w": 500, "import_w": 300, "export_w": 0, "bat_charge_w": 0, "bat_discharge_w": 200,
        "ev_w": 0, "soc": soc, "inverters": {"sb": {"power_w": 0}},
        "counters": {
            "grid_import_total_wh": imp_total, "grid_export_total_wh": 9000.0,
            "inv_total:sb": inv_total, "inv_ac_total:stp": hyb_total,
            "bat_charge_total_wh": None, "bat_discharge_total_wh": None,
        },
    }


def feed(acc, start, seconds, imp_at, soc_at, hyb_at=lambda ts: 80_000.0):
    for ts in range(start, start + seconds, 5):
        acc.add(ts, snap(ts, imp_at(ts), soc_at(ts), hyb_total=hyb_at(ts)))


def imp_at(ts):  # 300 W grid import all night
    return 1000.0 + (ts - T0) * 300 / 3600


def soc_at(ts):  # battery 10 kWh, 200 W discharge = 2 % per hour
    return 60.0 - (ts - T0) * 2 / 3600


def hyb_at(ts):  # the hybrid's AC yield grows with what the battery gives
    return 80_000.0 + (ts - T0) * 200 / 3600


def test_gap_while_running_is_filled_from_counters():
    db = Database(":memory:")
    acc = Accumulator(db, TZ, battery_wh=lambda: 10_000.0)
    feed(acc, T0, 600, imp_at, soc_at, hyb_at)  # 02:00-02:10
    gap_end = T0 + 3 * 3600  # nothing from 02:10 to 05:00
    feed(acc, gap_end, 600, imp_at, soc_at, hyb_at)
    acc.flush()
    est = db.query("SELECT * FROM samples WHERE source=? ORDER BY ts", (ESTIMATE,))
    # buckets 02:10 .. 04:55 are missing entirely
    assert len(est) == 34 and est[0]["ts"] == T0 + 600 and est[-1]["ts"] == gap_end - 300
    gap_s = gap_end - (T0 + 595)
    assert abs(sum(r["import_wh"] for r in est) - 300 * gap_s / 3600) < 1
    assert abs(sum(r["bat_discharge_wh"] for r in est) - 200 * gap_s / 3600) < 2
    # consumption = AC of all inverters + import - export = 200 + 300 W
    assert abs(sum(r["load_wh"] for r in est) - 500 * gap_s / 3600) < 2
    assert all(r["pv_wh"] == 0 for r in est)
    # the first live row after the gap holds only its own five minutes
    after = db.one("SELECT * FROM samples WHERE ts=?", (gap_end,))
    assert after["source"] == "live" and after["import_wh"] < 30
    assert acc.gaps.filled and acc.gaps.filled[0]["rows"] == 34
    assert db.one("SELECT source FROM daily")["source"] == "partly_estimated"


def test_gap_across_restart_is_filled():
    db = Database(":memory:")
    acc = Accumulator(db, TZ, battery_wh=lambda: 10_000.0)
    feed(acc, T0, 600, imp_at, soc_at)
    acc.flush()
    acc2 = Accumulator(db, TZ, battery_wh=lambda: 10_000.0)  # restarted an hour later
    feed(acc2, T0 + 3600, 400, imp_at, soc_at)
    est = db.query("SELECT * FROM samples WHERE source=?", (ESTIMATE,))
    assert len(est) == 10
    assert abs(sum(r["import_wh"] for r in est) - 300 * (3600 - 595) / 3600) < 1


def test_short_restart_leaves_no_estimate():
    db = Database(":memory:")
    acc = Accumulator(db, TZ)
    feed(acc, T0, 290, imp_at, soc_at)
    acc.flush()
    acc2 = Accumulator(db, TZ)
    feed(acc2, T0 + 320, 300, imp_at, soc_at)
    assert db.one("SELECT COUNT(*) AS n FROM samples WHERE source=?", (ESTIMATE,))["n"] == 0


def test_simulation_never_estimates():
    db = Database(":memory:")
    acc = Accumulator(db, TZ, source="sim")
    feed(acc, T0, 600, imp_at, soc_at)
    feed(acc, T0 + 7200, 600, imp_at, soc_at)
    assert db.one("SELECT COUNT(*) AS n FROM samples WHERE source=?", (ESTIMATE,))["n"] == 0


def test_missing_grid_counters_give_no_estimate():
    start = {"ts": 0, "counters": {"inv_total:a": 10.0}, "soc": 50}
    end = {"ts": 3600, "counters": {"inv_total:a": 1010.0}, "soc": 50}
    assert gap_totals(start, end, 3600, 10_000) is None


def test_gap_totals_by_day():
    c0 = {"grid_import_total_wh": 0.0, "grid_export_total_wh": 0.0, "inv_total:sb": 0.0, "inv_ac_total:stp": 0.0}
    c1 = {"grid_import_total_wh": 100.0, "grid_export_total_wh": 2000.0, "inv_total:sb": 3000.0, "inv_ac_total:stp": 2500.0}
    t = gap_totals({"ts": 0, "counters": c0, "soc": 40}, {"ts": 3600, "counters": c1, "soc": 50}, 3600, 10_000)
    # battery took 10 % of 10 kWh: the hybrid's PV = AC + 1000
    assert t["battery_net_wh"] == -1000
    assert t["inverters"] == {"sb": 3000.0, "stp": 3500.0}
    assert t["pv_wh"] == 6500
    # consumption straight from AC: 3000 + 2500 + 100 - 2000
    assert t["load_wh"] == 3600
    # a counter that went backwards (device swapped) is not trusted
    c1["inv_total:sb"] = -5.0
    t = gap_totals({"ts": 0, "counters": c0, "soc": 40}, {"ts": 3600, "counters": c1, "soc": 50}, 3600, 10_000)
    assert not t["complete"] and "sb" not in t["inverters"]


def test_estimate_follows_day_profile():
    db = Database(":memory:")
    day_before = T0 - 86400
    # yesterday: PV only from 10:00 to 11:00
    for ts in range(day_before, day_before + 86400, 300):
        hour = datetime.fromtimestamp(ts, TZ).hour
        pv = 500.0 if hour == 10 else 0.0
        db.execute("INSERT INTO samples (ts, pv_wh, load_wh, source) VALUES (?,?,?,'live')", (ts, pv, 100.0))
    from helio.gaps import fill_gap
    start = {"ts": T0 + 7 * 3600, "counters": {"grid_import_total_wh": 0.0, "grid_export_total_wh": 0.0, "inv_total:sb": 0.0}, "soc": None}
    end = {"ts": T0 + 11 * 3600, "counters": {"grid_import_total_wh": 400.0, "grid_export_total_wh": 1000.0, "inv_total:sb": 3000.0}, "soc": None}
    fill_gap(db, TZ, start, end, None)
    rows = db.query("SELECT ts, pv_wh, export_wh FROM samples WHERE source=?", (ESTIMATE,))
    by_hour = {}
    for r in rows:
        h = datetime.fromtimestamp(r["ts"], TZ).hour
        by_hour[h] = by_hour.get(h, 0) + r["pv_wh"]
    assert abs(sum(by_hour.values()) - 3000) < 1
    assert by_hour.get(10, 0) > 2999  # yesterday PV came only between 10 and 11 o'clock
    # export only where PV exceeds consumption
    assert all(r["export_wh"] == 0 for r in rows if r["pv_wh"] == 0)


def test_import_replaces_estimated_rows():
    db = Database(":memory:")
    ts = T0 + 900
    db.execute("INSERT INTO samples (ts, pv_wh, load_wh, import_wh, soc, source) VALUES (?, 1, 99, 99, 55, ?)", (ts, ESTIMATE))
    db.execute("INSERT INTO inverter_samples (ts, device, energy_wh, source) VALUES (?, 'sb', 1, ?)", (ts, ESTIMATE))
    db.execute("INSERT INTO samples (ts, pv_wh, load_wh, import_wh, source) VALUES (?, 0, 40, 40, 'live')", (ts + 300,))
    end = datetime.fromtimestamp(ts + 300, TZ).replace(tzinfo=None)  # label = end of interval
    end2 = datetime.fromtimestamp(ts + 600, TZ).replace(tzinfo=None)
    records = [
        {"when": end, "import": (12.0, True), "load": (12.0, True)},
        {"when": end2, "import": (7.0, True), "load": (7.0, True)},
    ]
    _write(db, "interval", records, TZ)
    row = db.one("SELECT * FROM samples WHERE ts=?", (ts,))
    assert row["source"] == "import" and row["import_wh"] == 12 and row["soc"] is None
    assert db.one("SELECT COUNT(*) AS n FROM inverter_samples WHERE source=?", (ESTIMATE,))["n"] == 0
    # measured rows stay untouched
    assert db.one("SELECT * FROM samples WHERE ts=?", (ts + 300,))["import_wh"] == 40


def test_day_source_labels():
    assert day_source({"live"}) == "live"
    assert day_source({"live", ESTIMATE}) == "partly_estimated"
    assert day_source({"live", ESTIMATE, "import"}) == "mixed"
    assert day_source({ESTIMATE}) == ESTIMATE


def _point(ts, imp, exp=0.0, soc=None, **inv):
    c = {"grid_import_total_wh": imp, "grid_export_total_wh": exp}
    c.update({k.replace("__", ":"): v for k, v in inv.items()})
    return {"ts": ts, "counters": c, "soc": soc}


def test_imported_day_is_never_replaced_by_an_estimate():
    from helio.gaps import fill_gap
    from helio.timeutil import day_bounds
    db = Database(":memory:")
    db.execute("INSERT INTO daily (day, import_wh, pv_wh, source) VALUES ('2026-11-28', 7777, 1234, 'import')")
    d0, d1 = day_bounds("2026-11-28", TZ)
    start = _point(d0 - 3600, 0.0, inv_total__sb=0.0)
    end = _point(d1 + 3600, 10_000.0, inv_total__sb=1500.0)
    r = fill_gap(db, TZ, start, end, None)
    row = db.one("SELECT * FROM daily WHERE day='2026-11-28'")
    assert row["source"] == "import" and row["import_wh"] == 7777
    assert db.one("SELECT COUNT(*) AS n FROM samples WHERE ts >= ? AND ts < ?", (d0, d1))["n"] == 0
    # the imported day is subtracted from the counter difference
    assert abs(r["import_wh"] - (10_000 - 7777)) < 1


def test_device_missing_on_the_last_poll_still_counts():
    db = Database(":memory:")
    acc = Accumulator(db, TZ, battery_wh=lambda: 10_000.0)
    feed(acc, T0, 600, imp_at, soc_at, hyb_at)
    # the very last poll before the outage misses the hybrid
    s = snap(T0 + 600, imp_at(T0 + 600), None)
    del s["counters"]["inv_ac_total:stp"]
    acc.add(T0 + 600, s)
    feed(acc, T0 + 3 * 3600, 600, imp_at, soc_at, hyb_at)
    info = acc.gaps.filled[0]
    gap_s = 3 * 3600 - 600
    assert info["complete"]
    assert abs(info["load_wh"] - 500 * gap_s / 3600) < 15


def test_pending_gap_survives_a_restart():
    db = Database(":memory:")
    acc = Accumulator(db, TZ, battery_wh=lambda: 10_000.0)
    feed(acc, T0, 600, imp_at, soc_at, hyb_at)
    # back after the gap, but the hybrid answers late: the gap waits
    for ts in range(T0 + 3600, T0 + 3600 + 120, 5):
        s = snap(ts, imp_at(ts), soc_at(ts), hyb_total=hyb_at(ts))
        del s["counters"]["inv_ac_total:stp"]
        acc.add(ts, s)
    assert acc.gaps.pending is not None
    acc2 = Accumulator(db, TZ, battery_wh=lambda: 10_000.0)  # restart while waiting
    feed(acc2, T0 + 3600 + 200, 400, imp_at, soc_at, hyb_at)
    assert db.one("SELECT COUNT(*) AS n FROM samples WHERE source=?", (ESTIMATE,))["n"] >= 10


def test_night_charging_from_the_grid_is_no_pv():
    from helio.gaps import fill_gap
    db = Database(":memory:")
    # history: no sun at night
    for ts in range(T0 - 86400, T0, 300):
        hour = datetime.fromtimestamp(ts, TZ).hour
        db.execute("INSERT INTO samples (ts, pv_wh, load_wh, source) VALUES (?,?,?,'live')", (ts, 300.0 if 10 <= hour < 15 else 0.0, 75.0))
    start = _point(T0, 0.0, soc=30, inv_total__sb=0.0, inv_ac_total__stp=0.0)
    end = _point(T0 + 3600, 2900.0, soc=50, inv_total__sb=0.0, inv_ac_total__stp=0.0)
    r = fill_gap(db, TZ, start, end, 10_000)
    assert r["pv_wh"] == 0
    # 2 kWh of the import went into the battery: the house used 900 Wh
    assert abs(r["load_wh"] - 900) < 1 and abs(r["bat_charge_wh"] - 2000) < 1
    soc = [x["soc"] for x in db.query("SELECT soc FROM samples WHERE source=? ORDER BY ts", (ESTIMATE,))]
    assert soc[-1] == 50


def test_partial_import_rebalances_the_rest_of_a_gap():
    db = Database(":memory:")
    acc = Accumulator(db, TZ, battery_wh=lambda: 10_000.0)
    feed(acc, T0, 600, imp_at, soc_at, hyb_at)
    feed(acc, T0 + 3 * 3600, 600, imp_at, soc_at, hyb_at)
    before = sum(r["import_wh"] for r in db.query("SELECT import_wh FROM samples WHERE source=?", (ESTIMATE,)))
    # an export covering the first hour of the gap with twice the import
    records = []
    for ts in range(T0 + 600, T0 + 600 + 3600, 900):
        end = datetime.fromtimestamp(ts + 900, TZ).replace(tzinfo=None)
        records.append({"when": end, "import": (150.0, True), "load": (150.0, True)})
    _write(db, "interval", records, TZ, 10_000.0)
    rows = db.query("SELECT import_wh, source FROM samples WHERE ts >= ? AND ts < ?", (T0 + 600, T0 + 3 * 3600))
    total = sum(r["import_wh"] for r in rows)
    assert abs(total - before) < 1  # still the counter difference
    assert {r["source"] for r in rows} == {"import", ESTIMATE}


def test_estimated_rows_keep_the_energy_balance():
    from helio.gaps import fill_gap
    db = Database(":memory:")
    # SoC says 2 kWh out, but the hybrid's AC rose only 0.9 kWh (losses, whole percent)
    start = _point(T0, 0.0, soc=60, inv_ac_total__stp=0.0)
    end = _point(T0 + 3 * 3600, 600.0, soc=40, inv_ac_total__stp=900.0)
    fill_gap(db, TZ, start, end, 10_000)
    s = db.one("SELECT SUM(pv_wh) pv, SUM(load_wh) l, SUM(import_wh) i, SUM(export_wh) e, SUM(bat_charge_wh) c, SUM(bat_discharge_wh) d FROM samples")
    assert abs(s["pv"] + s["i"] + s["d"] - s["l"] - s["e"] - s["c"]) < 1
    assert abs(s["l"] - 1500) < 1


def test_simulator_leftovers_do_not_break_a_fill():
    from helio.gaps import fill_gap
    db = Database(":memory:")
    db.execute("INSERT INTO samples (ts, import_wh, source) VALUES (?, 999, 'sim')", (T0 + 1800,))
    r = fill_gap(db, TZ, _point(T0, 0.0, inv_total__sb=0.0), _point(T0 + 3600, 300.0, inv_total__sb=0.0), None)
    assert r["rows"] == 10 and abs(r["import_wh"] - 300) < 1


def test_clock_going_back_is_no_gap():
    db = Database(":memory:")
    acc = Accumulator(db, TZ)
    feed(acc, T0, 600, imp_at, soc_at)
    feed(acc, T0 - 7200, 600, imp_at, soc_at)
    assert db.one("SELECT COUNT(*) AS n FROM samples WHERE source=?", (ESTIMATE,))["n"] == 0


@pytest.mark.skipif(bool(os.environ.get("HELIO_TEST_PG")), reason="SQLite upgrade path only")
def test_old_gaps_table_gets_the_complete_column():
    from helio.gaps import ensure_table
    db = Database(":memory:")
    db.execute("DROP TABLE gaps")
    db.execute("CREATE TABLE gaps (id INTEGER PRIMARY KEY, source TEXT, ts_from INTEGER, ts_to INTEGER, start TEXT, end TEXT, filled INTEGER)")
    ensure_table(db)
    assert "complete" in {r["name"] for r in db.query("PRAGMA table_info(gaps)")}


def test_morning_without_history_keeps_the_counted_pv():
    from helio.gaps import fill_gap
    db = Database(":memory:")
    day0 = int(datetime(2026, 6, 20, tzinfo=TZ).timestamp())
    # earlier mornings were gaps too: history only from 08:00
    for d in range(1, 4):
        for ts in range(day0 - d * 86400 + 8 * 3600, day0 - d * 86400 + 86400, 300):
            db.execute("INSERT INTO samples (ts, source, pv_wh, load_wh) VALUES (?, 'live', 50, 40)", (ts,))
    s = _point(day0 + 2 * 3600 + 600, 1000.0, 0.0, inv_total__sb=10_000.0)
    e = _point(day0 + 8 * 3600 + 120, 2000.0, 500.0, inv_total__sb=13_000.0)
    r = fill_gap(db, TZ, s, e, None)
    assert abs(r["pv_wh"] - 3000) < 1
    rows = db.query("SELECT ts, pv_wh FROM samples WHERE source=?", (ESTIMATE,))
    assert all(r["pv_wh"] == 0 for r in rows if datetime.fromtimestamp(r["ts"], TZ).hour < 6)


def test_daily_import_rebalances_the_other_days_of_a_gap():
    db = Database(":memory:")
    from helio.gaps import fill_gap
    from datetime import date
    a = int(datetime(2026, 10, 24, 22, 0, tzinfo=TZ).timestamp())
    b = int(datetime(2026, 10, 26, 8, 0, tzinfo=TZ).timestamp())
    s, e = _point(a, 0.0, inv_total__sb=0.0), _point(b, 14_000.0, inv_total__sb=0.0)
    r = fill_gap(db, TZ, s, e, None, record="live")
    assert r["rows"] == 419  # 34 h plus the extra hour of the clock change
    _write(db, "daily", [{"when": date(2026, 10, 25), "import": (9000.0, True)}], TZ)
    days = {d["day"]: d for d in db.query("SELECT day, import_wh, source FROM daily")}
    assert days["2026-10-25"]["source"] == "import" and days["2026-10-25"]["import_wh"] == 9000
    assert abs(sum(d["import_wh"] for d in days.values()) - 14_000) < 1


def test_partly_overlapping_imported_day_is_not_estimated():
    from helio.gaps import fill_gap
    from helio.timeutil import day_bounds
    db = Database(":memory:")
    db.execute("INSERT INTO daily (day, import_wh, source) VALUES ('2026-11-28', 5000, 'import')")
    d0, d1 = day_bounds("2026-11-28", TZ)
    r = fill_gap(db, TZ, _point(d1 - 6 * 3600, 0.0, inv_total__sb=0.0), _point(d1 + 3600, 7000.0, inv_total__sb=0.0), None)
    assert r["rows"] == 0 and "Tageswert" in r["reason"]
    assert db.one("SELECT COUNT(*) AS n FROM samples")["n"] == 0


def test_hybrid_without_battery_data_books_no_pv():
    t = gap_totals(_point(0, 0.0, inv_ac_total__stp=0.0), _point(3600, 0.0, inv_ac_total__stp=800.0), 3600, None)
    assert t["inverters"]["stp"] == 0 and not t["complete"]
    assert t["load_wh"] == 800  # consumption still exact from AC


def test_short_restart_keeps_the_counted_energy():
    db = Database(":memory:")
    acc = Accumulator(db, TZ)
    feed(acc, T0, 301, imp_at, soc_at)  # first bucket written at 02:05
    acc.flush()
    acc2 = Accumulator(db, TZ)
    feed(acc2, T0 + 595, 600, imp_at, soc_at)  # back at 02:09:55, no whole interval missing
    acc2.flush()
    total = db.one("SELECT SUM(import_wh) AS i FROM samples")["i"]
    last = T0 + 595 + 595
    assert abs(total - 300 * (last - T0) / 3600) < 3


def test_damaged_pending_gap_does_not_stop_recording():
    db = Database(":memory:")
    db.execute("INSERT INTO meta (key, value) VALUES ('gap_pending:live', ?)", ('{"start": {"ts": 1, "counters": {}}, "end": {"ts": 2}}',))
    acc = Accumulator(db, TZ)
    feed(acc, T0, 700, imp_at, soc_at)
    assert db.one("SELECT COUNT(*) AS n FROM samples WHERE source='live'")["n"] >= 1
