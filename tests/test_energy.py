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


def test_new_leader_continues_the_open_bucket_after_a_crash():
    """The leader dies three minutes into a bucket; the next one restores the checkpoint (a
    JSON round trip, as through the runtime table) and the bucket ends up complete."""
    import json

    def run(split: int | None):
        db = Database(":memory:")
        acc = Accumulator(db, TZ, source="sim")
        t0 = 1_800_000_000 - 1_800_000_000 % 300
        closed = None
        for i in range(0, 61):
            ts = t0 + i * 5
            if split is not None and i == split:
                saved = json.loads(json.dumps(acc.checkpoint()))
                acc = Accumulator(db, TZ, source="sim")  # the new leader
                assert acc.restore(saved, ts)
            c = {"grid_import_total_wh": 1000.0 + i * 5 * 900 / 3600, "grid_export_total_wh": 0.0, "bat_charge_total_wh": 0.0, "bat_discharge_total_wh": 0.0}
            s = {"pv_w": 0, "load_w": 900, "import_w": 900, "export_w": 0, "bat_charge_w": 0, "bat_discharge_w": 0, "ev_w": 0, "soc": 50, "load_from_ac": True, "inverters": {}, "counters": c}
            closed = acc.add(ts, s) or closed
        return closed

    whole, handed_over = run(None), run(36)
    for key in ("import_wh", "load_wh"):
        assert abs(whole[key] - handed_over[key]) < 0.01, key
    # a checkpoint with a whole bucket in between (here: decades) is not continued
    db = Database(":memory:")
    acc = Accumulator(db, TZ, source="sim")
    assert not acc.restore({"bucket": {"start": 0, "last_ts": 1.0}}, 1_800_000_000)


def _hybrid_run(pause: tuple[int, int] | None, mode: str):
    """Three buckets of a hybrid (consumption integrated) at constant power, 5 s steps. With a
    pause (from, to as step numbers) the samples in between are missing and, depending on
    `mode`, the same accumulator goes on ("stall"), a new one takes over the checkpoint
    ("crash"), or the old one flushes and a new one takes over ("restart")."""
    import json

    db = Database(":memory:")
    acc = Accumulator(db, TZ, source="live")
    t0 = 1_800_000_000 - 1_800_000_000 % 300
    for i in range(0, 180):
        ts = t0 + i * 5
        if pause and pause[0] <= i < pause[1]:
            continue
        if pause and i == pause[1] and mode != "stall":
            if mode == "restart":
                acc.flush()
            saved = json.loads(json.dumps(acc.checkpoint()))
            acc = Accumulator(db, TZ, source="live")
            assert acc.restore(saved, ts)
        c = {"grid_import_total_wh": 1000.0 + i * 5 * 1400 / 3600, "grid_export_total_wh": 0.0, "bat_charge_total_wh": 0.0, "bat_discharge_total_wh": 0.0}
        s = {"pv_w": 0, "load_w": 1400, "import_w": 1400, "export_w": 0, "bat_charge_w": 0, "bat_discharge_w": 0, "ev_w": 500, "soc": 50, "load_from_ac": True, "inverters": {}, "counters": c}
        acc.add(ts, s)
    acc.flush()
    rows = db.query("SELECT * FROM samples ORDER BY ts")
    totals = {k: sum(r[k] or 0 for r in rows) for k in ("import_wh", "load_wh", "ev_wh")}
    return totals, rows


def test_short_pauses_are_bridged_not_lost():
    whole, _ = _hybrid_run(None, "")
    # steps 40..52 lie inside the first bucket, 50..75 cross the boundary at step 60
    for pause, mode in [((40, 52), "stall"), ((40, 52), "crash"), ((40, 52), "restart"),
                        ((50, 75), "stall"), ((50, 75), "crash"), ((50, 75), "restart")]:
        totals, rows = _hybrid_run(pause, mode)
        for key in ("import_wh", "load_wh", "ev_wh"):
            assert abs(whole[key] - totals[key]) < 0.05, (pause, mode, key, whole[key], totals[key])
        # no estimate on top of the bridged minutes, and the boundary split stays exact
        assert {r["source"] for r in rows} == {"live"}, (pause, mode)


def test_pause_across_the_boundary_is_split_at_the_boundary():
    _, rows = _hybrid_run((50, 75), "crash")
    # the first bucket ends at the boundary (the pause starts at step 50 = 250 s)
    assert abs(rows[0]["load_wh"] - 1400 * 300 / 3600) < 0.05
    assert abs(rows[0]["import_wh"] - 1400 * 300 / 3600) < 0.05


def test_a_whole_missing_bucket_is_not_bridged():
    import json

    db = Database(":memory:")
    acc = Accumulator(db, TZ, source="live")
    t0 = 1_800_000_000 - 1_800_000_000 % 300
    s = {"pv_w": 0, "load_w": 1400, "import_w": 1400, "export_w": 0, "bat_charge_w": 0, "bat_discharge_w": 0, "ev_w": 0, "soc": 50, "load_from_ac": True, "inverters": {}, "counters": {}}
    acc.add(t0 + 10, s)
    acc.add(t0 + 20, s)
    saved = json.loads(json.dumps(acc.checkpoint()))
    assert not Accumulator(db, TZ, source="live").restore(saved, t0 + 600 + 5)
    assert Accumulator(db, TZ, source="live").restore(saved, t0 + 300 + 5)


def test_merge_with_the_written_row_survives_a_second_handover():
    """Graceful stop at 60 s (row written), the next run continues, crashes at 120 s, a third
    run continues: the row ends up with the whole five minutes, not only the last part."""
    import json

    db = Database(":memory:")
    t0 = 1_800_000_000 - 1_800_000_000 % 300
    s = {"pv_w": 0, "load_w": 1200, "import_w": 1200, "export_w": 0, "bat_charge_w": 0, "bat_discharge_w": 0, "ev_w": 0, "soc": 50, "load_from_ac": True, "inverters": {}, "counters": {}}
    acc = Accumulator(db, TZ, source="sim")
    for i in range(0, 13):
        acc.add(t0 + i * 5, s)
    acc.flush()
    saved = json.loads(json.dumps(acc.checkpoint()))
    acc = Accumulator(db, TZ, source="sim")
    assert acc.restore(saved, t0 + 65)
    for i in range(13, 25):
        acc.add(t0 + i * 5, s)
    saved = json.loads(json.dumps(acc.checkpoint()))  # crash: no flush
    acc = Accumulator(db, TZ, source="sim")
    assert acc.restore(saved, t0 + 125)
    for i in range(25, 61):
        acc.add(t0 + i * 5, s)
    row = db.one("SELECT load_wh FROM samples WHERE ts=?", (t0,))
    assert abs(row["load_wh"] - 1200 * 295 / 3600) < 0.1  # first to last sample, as without hand-overs


def test_a_repeated_close_after_a_crash_does_not_add_twice():
    """A run continues a row written at a graceful stop, closes the bucket (row = written +
    its part), then dies before its hand-over entry says so. The next run restores the older
    entry and closes the bucket again: the row is replaced, not added to a second time."""
    import json

    db = Database(":memory:")
    t0 = 1_800_000_000 - 1_800_000_000 % 300
    s = {"pv_w": 0, "load_w": 1200, "import_w": 1200, "export_w": 0, "bat_charge_w": 0, "bat_discharge_w": 0, "ev_w": 0, "soc": 50, "load_from_ac": True, "inverters": {}, "counters": {}}
    acc = Accumulator(db, TZ, source="sim")
    for i in range(0, 13):
        acc.add(t0 + i * 5, s)
    acc.flush()
    saved = json.loads(json.dumps(acc.checkpoint()))
    acc = Accumulator(db, TZ, source="sim")
    assert acc.restore(saved, t0 + 65)
    for i in range(13, 58):
        acc.add(t0 + i * 5, s)
    stale = json.loads(json.dumps(acc.checkpoint()))  # the last entry that got written
    for i in range(58, 61):
        acc.add(t0 + i * 5, s)  # closes the bucket; then the process dies
    acc = Accumulator(db, TZ, source="sim")
    assert acc.restore(stale, t0 + 302)
    acc.add(t0 + 302, s)
    row = db.one("SELECT load_wh FROM samples WHERE ts=?", (t0,))
    # up to the last sample of the restored entry (285 s); the rest went to the next bucket
    assert abs(row["load_wh"] - 1200 * 285 / 3600) < 1, row  # not ~95 + another ~95
