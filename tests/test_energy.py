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




def test_unwritten_interval_counts_on_every_page():
    from zoneinfo import ZoneInfo
    from helio.stats import Stats
    db = Database(":memory:")
    db.execute("INSERT INTO daily (day, pv_wh, load_wh, source) VALUES ('2026-11-29', 100, 50, 'live')")
    st = Stats(db, ZoneInfo("Europe/Berlin"), lambda: {"feedin_ct": 8, "import_ct": 35, "import_mode": "fixed", "dynamic_surcharge_ct": 0, "vat_percent": 19})
    st.live_extra = lambda: ("2026-11-29", {"pv_wh": 10.0, "load_wh": 5.0})
    day = st.day("2026-11-29")["totals"]
    month = st.month("2026-11")["totals"]
    year = st.year(2026)["totals"]
    assert day["pv_wh"] == month["pv_wh"] == year["pv_wh"] == 110
    assert month["load_wh"] == 55
    # a day without a written row yet still shows up
    st.live_extra = lambda: ("2026-11-30", {"pv_wh": 7.0})
    assert st.month("2026-11")["totals"]["pv_wh"] == 107


def test_day_reports_recording_gaps():
    from datetime import datetime
    from helio.stats import Stats
    db = Database(":memory:")
    base = int(datetime(2026, 11, 28, 0, 0, tzinfo=TZ).timestamp())
    stamps = [base + i * 300 for i in range(0, 26)] + [base + 8 * 3600 + i * 300 for i in range(0, 12)]
    for ts in stamps:
        db.execute("INSERT INTO samples (ts) VALUES (?)", (ts,))
    st = Stats(db, TZ, lambda: {"feedin_ct": 8, "import_ct": 35, "import_mode": "fixed", "dynamic_surcharge_ct": 0, "vat_percent": 19})
    # the past day ends with a gap from the last row to midnight
    assert st.gaps("2026-11-28") == [[base + 25 * 300 + 300, base + 8 * 3600], [base + 8 * 3600 + 11 * 300 + 300, base + 24 * 3600]]


def test_gaps_skip_imported_days():
    from datetime import datetime
    from helio.stats import Stats
    db = Database(":memory:")
    base = int(datetime(2026, 11, 27, 0, 0, tzinfo=TZ).timestamp())
    db.execute("INSERT INTO samples (ts) VALUES (?)", (base + 3600,))
    db.execute("INSERT INTO daily (day, pv_wh, load_wh, source) VALUES ('2026-11-27', 100, 50, 'import')")
    st = Stats(db, TZ, lambda: {"feedin_ct": 8, "import_ct": 35, "import_mode": "fixed", "dynamic_surcharge_ct": 0, "vat_percent": 19})
    assert st.gaps("2026-11-27") == []


def test_gaps_report_stretches_of_fifteen_minutes_or_more():
    from datetime import datetime
    from helio.stats import Stats
    db = Database(":memory:")
    base = int(datetime(2026, 11, 26, 0, 0, tzinfo=TZ).timestamp())
    # stretch of exactly 15 min (reported), then one of 13 min (not), then rows to midnight
    stamps = [base, base + 1200, base + 1200 + 1080] + [base + 2280 + i * 300 for i in range(1, 280) if base + 2280 + i * 300 < base + 86400]
    for ts in stamps:
        db.execute("INSERT INTO samples (ts) VALUES (?)", (ts,))
    st = Stats(db, TZ, lambda: {"feedin_ct": 8, "import_ct": 35, "import_mode": "fixed", "dynamic_surcharge_ct": 0, "vat_percent": 19})
    assert st.gaps("2026-11-26") == [[base + 300, base + 1200]]
