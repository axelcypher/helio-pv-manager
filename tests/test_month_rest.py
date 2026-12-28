"""A monthly total and finer values of the same month: the month keeps its sum, whatever comes
first, in however many parts, and only what no day holds stays as the monthly value."""

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from helio import db as db_module
from helio import importer
from helio.analysis import Analysis
from helio.db import Database
from helio.energy import refresh_day, write_sample
from helio.importer import run_import
from helio.stats import Stats
from helio.timeutil import day_bounds

BERLIN = ZoneInfo("Europe/Berlin")
MONTHLY = "Monat;PV-Erzeugung [kWh];Netzbezug [kWh];Batterieladung [kWh]\n06.2026;950;60;120\n07.2026;990;50;130\n".encode()
TARIFF = {"feedin_ct": 8.0, "import_ct": 30.0, "import_mode": "fixed", "dynamic_surcharge_ct": 0, "vat_percent": 0, "monthly_base_eur": 0}


def local(text, zone=BERLIN):
    return int(datetime.fromisoformat(text).replace(tzinfo=zone).timestamp())


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """The time of the import; the default is long after the exported months."""
    now = [float(local("2027-01-01"))]
    monkeypatch.setattr(importer.time, "time", lambda: now[0])
    return now


DAY, GRID = 57.6, 8.64  # kWh a day in the quarter-hour exports: 2.4 kW from the roof, 0.36 kW from the grid


def quarters(first, last, zone=BERLIN):
    rows = [f"{datetime.fromtimestamp(ts + 900, zone):%d.%m.%Y %H:%M};2,4;0,36" for ts in range(local(first, zone), local(last, zone), 900)]
    return "\n".join(["Zeit;PV-Erzeugung [kW];Netzbezug [kW]", *rows]).encode()


def month(db, key, zone=BERLIN):
    t = Stats(db, zone, lambda: TARIFF).month(key)["totals"]
    return tuple(round(t[f] / 1000, 1) for f in ("pv_wh", "import_wh", "bat_charge_wh"))


def rest(db, key="2026-06"):
    r = db.one("SELECT * FROM month_totals WHERE month=?", (key,))
    return r and tuple(round(r[f"rest_{f}"] / 1000, 1) for f in ("pv_wh", "import_wh", "bat_charge_wh"))


def measure(db, first, last, pv=100.0, imp=10.0, source="live"):
    for ts in range(first, last, 300):
        write_sample(db, {"ts": ts, "pv_wh": pv, "import_wh": imp, "source": source})
    day = datetime.fromtimestamp(first, BERLIN).date()
    while day <= datetime.fromtimestamp(last - 1, BERLIN).date():
        refresh_day(db, day.isoformat(), BERLIN)
        day += timedelta(days=1)


# --- order, parts, repetition -----------------------------------------------------------------
WEEK = quarters("2026-06-15", "2026-06-22")


@pytest.mark.parametrize("files", [
    [MONTHLY, WEEK],
    [WEEK, MONTHLY],
    [MONTHLY, quarters("2026-06-15", "2026-06-17T12:00"), quarters("2026-06-17T12:00", "2026-06-22")],
    [quarters("2026-06-15", "2026-06-17T12:00"), MONTHLY, quarters("2026-06-17T12:00", "2026-06-22")],
    [MONTHLY, WEEK, WEEK + b"\n", MONTHLY + b"\n"],
    [MONTHLY, quarters("2026-06-15", "2026-06-20"), quarters("2026-06-18", "2026-06-22")],
], ids=["month-first", "month-last", "two-parts", "month-between", "all-again", "overlapping"])
def test_the_month_keeps_its_sum_and_the_rest_stays(files):
    db = Database(":memory:")
    for i, content in enumerate(files):
        run_import(db, content, f"{i}.csv", BERLIN)
    assert rest(db) == (546.8, 0, 120)  # 60.5 kWh from the grid in the week: more than the total, never below zero
    assert month(db, "2026-06") == (950, 60.5, 120)
    assert month(db, "2026-07") == (990, 50, 130)  # the other month of the file is untouched
    assert db.one("SELECT source FROM daily WHERE day='2026-07-01'")["source"] == "import_month"
    assert db.one("SELECT pv_wh, source FROM daily WHERE day='2026-06-15'") == {"pv_wh": 57600, "source": "import"}


def test_the_same_file_is_refused_and_changes_nothing():
    db = Database(":memory:")
    for content in (MONTHLY, WEEK, WEEK, MONTHLY):
        last = run_import(db, content, "x.csv", BERLIN)
    assert last["already_imported"] and month(db, "2026-06")[0] == 950


@pytest.mark.parametrize("order", [1, -1])
def test_the_first_day_has_its_own_values_beside_the_rest(order):
    """A total alone is stored under the 1st; values of that day must not replace it."""
    db = Database(":memory:")
    for i, content in enumerate([MONTHLY, quarters("2026-06-01", "2026-06-02")][::order]):
        run_import(db, content, f"{i}.csv", BERLIN)
    assert db.one("SELECT pv_wh, source FROM daily WHERE day='2026-06-01'") == {"pv_wh": 57600, "source": "import"}
    assert rest(db) == (892.4, 51.4, 120) and month(db, "2026-06") == (950, 60, 120)


@pytest.mark.parametrize("order", [1, -1])
def test_a_whole_month_of_quarter_hours_keeps_what_the_export_lacks(order):
    db = Database(":memory:")
    total = "Monat;PV-Erzeugung [kWh];Netzbezug [kWh];Batterieladung [kWh]\n06.2026;1728;259,2;120\n".encode()
    for i, content in enumerate([total, quarters("2026-06-01", "2026-07-01")][::order]):
        run_import(db, content, f"{i}.csv", BERLIN)
    assert rest(db) == (0, 0, 120) and month(db, "2026-06") == (1728, 259.2, 120)


def test_a_corrected_total_replaces_the_old_one():
    db = Database(":memory:")
    run_import(db, MONTHLY, "a.csv", BERLIN)
    run_import(db, WEEK, "b.csv", BERLIN)
    run_import(db, "Monat;PV-Erzeugung [kWh]\n06.2026;1000\n".encode(), "c.csv", BERLIN)
    assert month(db, "2026-06") == (1000, 60.5, 120)  # columns the new file lacks keep their total


def test_empty_quarter_hours_and_a_broken_off_import_leave_the_total(monkeypatch):
    db = Database(":memory:")
    run_import(db, MONTHLY, "a.csv", BERLIN)
    run_import(db, "Zeit;PV-Erzeugung [kW];Netzbezug [kW]\n01.06.2026 00:15;;\n01.06.2026 00:30;;\n".encode(), "leer.csv", BERLIN)
    assert rest(db) is None and month(db, "2026-06") == (950, 60, 120)
    book, calls = importer.refresh_day, []

    def second_fails(*args):
        calls.append(args)
        book(*args)
        if len(calls) == 2:
            raise OSError("disk full")

    monkeypatch.setattr(importer, "refresh_day", second_fails)
    with pytest.raises(OSError):
        run_import(db, WEEK, "woche.csv", BERLIN)
    assert rest(db)[0] == 892.4 and month(db, "2026-06")[0] == 950
    monkeypatch.setattr(importer, "refresh_day", book)
    run_import(db, WEEK, "woche.csv", BERLIN)
    assert rest(db)[0] == 546.8 and month(db, "2026-06")[0] == 950


# --- daily values: as before --------------------------------------------------------------------
def test_daily_values_replace_the_total_and_its_rest():
    daily = "Datum;PV-Erzeugung [kWh]\n10.06.2026;40\n".encode()
    db = Database(":memory:")
    for i, content in enumerate([MONTHLY, WEEK, daily]):
        run_import(db, content, f"{i}.csv", BERLIN)
    assert rest(db) is None and month(db, "2026-06")[0] == round(40 + 7 * DAY, 1)
    run_import(db, MONTHLY + b"\n", "noch einmal.csv", BERLIN)
    assert rest(db) is None and month(db, "2026-06")[0] == round(40 + 7 * DAY, 1)


# --- measured values ------------------------------------------------------------------------------
@pytest.mark.parametrize("with_week", [False, True])
def test_a_month_measured_in_part_gets_the_rest_of_its_total(with_week):
    """Helio started on the 20th at noon: 28.8 kWh a day since then."""
    db = Database(":memory:")
    measure(db, local("2026-06-20T12:00"), local("2026-07-01"))
    if with_week:  # overlaps the measured days, which win
        run_import(db, WEEK, "woche.csv", BERLIN)
    run_import(db, MONTHLY, "monate.csv", BERLIN)
    measured, imported = 10.5 * 28.8, 5.5 * DAY if with_week else 0
    assert rest(db)[0] == pytest.approx(950 - measured - imported, abs=0.1)
    assert month(db, "2026-06")[0] == 950
    assert db.one("SELECT SUM(pv_wh) AS s FROM samples WHERE source='live'")["s"] == pytest.approx(measured * 1000)


def test_a_month_helio_recorded_completely_keeps_its_own_sum():
    db = Database(":memory:")
    measure(db, local("2026-06-01"), local("2026-07-01"))
    assert run_import(db, MONTHLY, "monate.csv", BERLIN)["written"] == 1  # July
    assert rest(db) is None and month(db, "2026-06")[0] == 864


@pytest.mark.parametrize("months", [["05.2026;700", "06.2026;300"], ["06.2026;300", "05.2026;700"]], ids=["ascending", "descending"])
def test_what_is_measured_after_the_import_counts_on_top(clock, months):
    """The total of the running month was imported on the 10th at noon."""
    db = Database(":memory:")
    clock[0] = float(local("2026-06-10T12:00"))
    run_import(db, "\n".join(["Monat;PV-Erzeugung [kWh]", *months]).encode(), "monate.csv", BERLIN)
    measure(db, local("2026-06-10T12:00"), local("2026-06-13"))
    assert month(db, "2026-06")[0] == 300 + 2.5 * 28.8 and rest(db)[0] == 300
    clock[0] = float(local("2026-06-13"))
    run_import(db, quarters("2026-06-08", "2026-06-10"), "tage.csv", BERLIN)
    assert rest(db)[0] == round(300 - 2 * DAY, 1)
    assert month(db, "2026-06")[0] == 300 + 2.5 * 28.8
    # the day of the import: its imported morning is part of the total, the measured afternoon is not
    run_import(db, quarters("2026-06-10", "2026-06-11"), "tag.csv", BERLIN)
    assert rest(db)[0] == 300 - 2.5 * DAY
    assert month(db, "2026-06")[0] == 300 + 2.5 * 28.8


def test_measured_values_of_the_first_do_not_replace_the_total(clock):
    db = Database(":memory:")
    clock[0] = float(local("2026-06-01T00:10"))
    run_import(db, "Monat;PV-Erzeugung [kWh]\n06.2026;3\n".encode(), "monat.csv", BERLIN)
    measure(db, local("2026-06-01T00:10"), local("2026-06-02"))
    assert month(db, "2026-06")[0] == pytest.approx(3 + 28.8, abs=0.3)


def test_simulated_values_are_no_part_of_a_total():
    db = Database(":memory:")
    run_import(db, MONTHLY, "monate.csv", BERLIN)
    measure(db, local("2026-06-05"), local("2026-06-06"), source="sim")
    assert rest(db)[0] == 950


# --- borders of the month ----------------------------------------------------------------------
@pytest.mark.parametrize("zone", [BERLIN, ZoneInfo("America/New_York"), ZoneInfo("UTC"), ZoneInfo("Pacific/Auckland")], ids=str)
@pytest.mark.parametrize("order", [1, -1])
def test_a_week_across_two_months_counts_in_each(zone, order):
    db = Database(":memory:")
    for i, content in enumerate([MONTHLY, quarters("2026-06-29", "2026-07-04", zone)][::order]):
        run_import(db, content, f"{i}.csv", zone)
    assert (rest(db, "2026-06")[0], rest(db, "2026-07")[0]) == (834.8, 817.2)
    assert month(db, "2026-06", zone)[0] == 950 and month(db, "2026-07", zone)[0] == 990


@pytest.mark.parametrize("key, day, hours", [("2026-03", "2026-03-29", 23), ("2026-10", "2026-10-25", 25), ("2026-12", "2026-12-31", 24)])
def test_days_of_the_time_change_and_the_end_of_the_year(key, day, hours):
    start, end = day_bounds(day, BERLIN)
    db = Database(":memory:")
    run_import(db, f"Monat;PV-Erzeugung [kWh]\n{key[5:]}.{key[:4]};500\n".encode(), "monat.csv", BERLIN)
    text = "\n".join(["Zeit;PV-Erzeugung [kW]", *(f"{datetime.fromtimestamp(ts + 900, BERLIN):%d.%m.%Y %H:%M};2,4" for ts in range(start, end, 900))])
    run_import(db, text.encode(), "tag.csv", BERLIN)
    assert rest(db, key)[0] == round(500 - 2.4 * hours, 1) and month(db, key)[0] == 500


# --- what is shown ---------------------------------------------------------------------------------
def test_every_view_counts_the_rest_once():
    db = Database(":memory:")
    run_import(db, MONTHLY, "monate.csv", BERLIN)
    run_import(db, quarters("2026-06-01", "2026-06-08"), "woche.csv", BERLIN)
    st = Stats(db, BERLIN, lambda: TARIFF)
    assert st.year(2026)["totals"]["pv_wh"] == st.total()["totals"]["pv_wh"] == 1_940_000
    assert [b["pv_wh"] for b in st.year(2026)["buckets"]] == [950_000, 990_000]
    # 60.48 kWh from the grid in the week, 50 kWh in July; the rest of June has none
    assert st.month("2026-06")["finance"]["import_cost_eur"] == pytest.approx(60.48 * 0.3, abs=0.01)
    assert st.total()["finance"]["import_cost_eur"] == pytest.approx(110.48 * 0.3, abs=0.01)
    assert st.month("2026-06")["finance"]["savings_eur"] == pytest.approx(950 * 0.3, abs=0.05)
    # a week and a day show only what is known of them
    assert st.week("2026-06-01")["totals"]["pv_wh"] == 7 * 57600
    assert st.day("2026-06-01")["totals"]["pv_wh"] == 57600
    assert st.month("2026-06")["buckets"][0]["days"] == 1
    analysis = Analysis(db, BERLIN, lambda key: {})
    compared = analysis.compare()
    assert compared["years"]["2026"][5:7] == [950_000, 990_000] and compared["days"]["2026"][5] == 30
    assert analysis.battery("2026-06-01", "2026-07-01", "month")["charge_wh"] == 120_000
    assert analysis.battery("2026-06-01", "2026-07-01", "month")["days"] == 7


def test_the_minutes_not_yet_written_count_once_on_the_first():
    db = Database(":memory:")
    run_import(db, MONTHLY, "monate.csv", BERLIN)
    run_import(db, quarters("2026-06-01", "2026-06-02"), "tag.csv", BERLIN)
    st = Stats(db, BERLIN, lambda: TARIFF)
    st.live_extra = lambda: ("2026-06-01", {"pv_wh": 500.0})
    assert st.month("2026-06")["totals"]["pv_wh"] == 950_500


def test_a_rest_without_values_on_the_first_is_the_begin_of_the_data():
    db = Database(":memory:")
    run_import(db, MONTHLY, "monate.csv", BERLIN)
    run_import(db, WEEK, "woche.csv", BERLIN)
    st = Stats(db, BERLIN, lambda: TARIFF)
    assert st.bounds() == {"first": "2026-06-01", "last": "2026-07-01"}
    day = st.day("2026-06-01")
    assert (day["source"], day["totals"]["pv_wh"]) == ("import_month", 546_800)
    json.dumps(day)


# --- stored before this version -------------------------------------------------------------------
def test_a_total_stored_by_an_older_version_is_split_on_the_next_import(tmp_path):
    path = str(tmp_path / "helio.db")
    db = db_module.Database(path)
    run_import(db, MONTHLY, "monate.csv", BERLIN)
    db.execute("DROP TABLE month_totals")  # the older version has no such table
    db.close()
    db = db_module.Database(path)
    assert month(db, "2026-06") == (950, 60, 120)
    run_import(db, WEEK, "woche.csv", BERLIN)
    assert month(db, "2026-06") == (950, 60.5, 120)


def test_months_counted_twice_by_an_older_version_stay_until_the_next_import():
    db = Database(":memory:")
    run_import(db, MONTHLY, "monate.csv", BERLIN)
    db.execute("INSERT INTO daily (day, pv_wh, source) VALUES ('2026-06-16', 40000, 'import')")
    assert month(db, "2026-06")[0] == 990
    measure(db, local("2027-01-01"), local("2027-01-02"))  # the recording goes on: nothing changes
    assert month(db, "2026-06")[0] == 990 and rest(db) is None
