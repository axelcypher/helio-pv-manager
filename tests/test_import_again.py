"""Imports that meet each other: overlapping and broken-off files, the days of the time change,
and exports of different resolution for the same days. Nothing twice, nothing lost."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from helio import importer
from helio.db import Database
from helio.energy import Accumulator, refresh_day, write_sample
from helio.importer import run_import
from helio.timeutil import day_bounds

BERLIN = ZoneInfo("Europe/Berlin")
INTERVAL = 900
HEADER = "Zeit;PV-Erzeugung [kW];Netzbezug [kW]"


@pytest.fixture(autouse=True)
def later(monkeypatch):
    """Exports describe the past: all dates in this file lie before "now"."""
    monkeypatch.setattr(importer.time, "time", lambda: datetime(2027, 1, 1, tzinfo=BERLIN).timestamp())


def local(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=BERLIN).timestamp())


def kw(ts):
    """Generation of the interval that starts at `ts`: a value that tells neighbours apart."""
    return round((ts // INTERVAL % 97) / 20, 2)


def export(first, last, label=lambda end: datetime.fromtimestamp(end, BERLIN)):
    """Quarter-hour values from `first` to `last`, each with the local time at which it ends."""
    rows = [f"{label(ts + INTERVAL):%d.%m.%Y %H:%M};{str(kw(ts)).replace('.', ',')};0,4" for ts in range(first, last, INTERVAL)]
    return "\n".join([HEADER, *rows]).encode()


def days(db):
    return {r["day"]: (r["pv_wh"], r["import_wh"], r["source"]) for r in db.query("SELECT * FROM daily ORDER BY day")}


def expected_day(day):
    start, end = day_bounds(day, BERLIN)
    hours = (end - start) / 3600
    return (pytest.approx(sum(kw(ts) * 250 for ts in range(start, end, INTERVAL)), abs=2), pytest.approx(400 * hours, abs=2), "import")


# --- the same days again --------------------------------------------------------------------
@pytest.mark.parametrize("order", [(0, 1), (1, 0), (0, 1, 0)])
def test_overlapping_exports_count_every_interval_once(order):
    files = [export(local("2026-06-08"), local("2026-06-15")), export(local("2026-06-13T12:00"), local("2026-06-18"))]
    db = Database(":memory:")
    for i, n in enumerate(order):
        # the third time the first week in another file (its export date differs)
        run_import(db, files[n] + b"\n" * i, f"woche-{i}.csv", BERLIN)
    assert days(db) == {f"2026-06-{d:02d}": expected_day(f"2026-06-{d:02d}") for d in range(8, 18)}


def test_a_broken_off_import_can_be_repeated(monkeypatch):
    content = export(local("2026-06-08"), local("2026-06-15"))
    db = Database(":memory:")
    refresh_day, calls = importer.refresh_day, []

    def third_fails(*args):
        calls.append(args)
        if len(calls) == 3:
            raise OSError("database or disk is full")
        refresh_day(*args)

    monkeypatch.setattr(importer, "refresh_day", third_fails)
    with pytest.raises(OSError):
        run_import(db, content, "woche.csv", BERLIN)
    # whole days or nothing, and the file does not count as imported
    assert days(db) == {d: expected_day(d) for d in ("2026-06-08", "2026-06-09")}
    assert db.one("SELECT COUNT(*) AS n FROM samples")["n"] == 2 * 288
    monkeypatch.setattr(importer, "refresh_day", refresh_day)
    assert not run_import(db, content, "woche.csv", BERLIN)["already_imported"]
    complete = {f"2026-06-{d:02d}": expected_day(f"2026-06-{d:02d}") for d in range(8, 15)}
    assert days(db) == complete
    # and once more: refused, nothing changes
    again = run_import(db, content, "kopie.csv", BERLIN)
    assert again["already_imported"] and "written" not in again
    assert days(db) == complete


@pytest.mark.parametrize("variant", [
    lambda text: text.replace("\n", "\r\n").encode("utf-8-sig"),
    lambda text: "\n".join(";".join(f'"{cell}"' for cell in line.split(";")) for line in text.splitlines()).encode(),
    lambda text: ("Anlage;Müller Süd\nZeitraum;8. bis 9. März, Überblick für Köln\nÄnderungen;größer\n" + text).encode("latin-1"),
])
def test_line_ends_quotes_and_encoding_do_not_change_the_values(variant):
    text = export(local("2026-06-08"), local("2026-06-10")).decode()
    db = Database(":memory:")
    run_import(db, variant(text), "export.csv", BERLIN)
    assert days(db) == {d: expected_day(d) for d in ("2026-06-08", "2026-06-09")}


# --- the days of the time change -------------------------------------------------------------
def summer_time_label(end):
    """The last interval before the clock goes back ends at 03:00, not at 02:00."""
    wall = datetime.fromtimestamp(end - INTERVAL, BERLIN).replace(tzinfo=None)
    return wall + timedelta(seconds=INTERVAL)


@pytest.mark.parametrize("day, label", [
    ("2026-03-29", lambda end: datetime.fromtimestamp(end, BERLIN)),
    ("2026-03-29", summer_time_label),
    ("2026-10-25", lambda end: datetime.fromtimestamp(end, BERLIN)),
    ("2026-10-25", summer_time_label),
], ids=["spring-new-time", "spring-old-time", "autumn-new-time", "autumn-old-time"])
def test_every_quarter_of_an_hour_keeps_its_place_when_the_clock_changes(day, label):
    start, end = day_bounds(day, BERLIN)
    db = Database(":memory:")
    run_import(db, export(start, end, label), "tag.csv", BERLIN)
    rows = {r["ts"]: r["pv_w"] for r in db.query("SELECT ts, pv_w FROM samples")}
    assert rows == {ts: pytest.approx(kw(ts // INTERVAL * INTERVAL) * 1000, abs=0.1) for ts in range(start, end, 300)}
    assert days(db) == {day: expected_day(day)}


@pytest.mark.parametrize("label", [lambda end: datetime.fromtimestamp(end, BERLIN), lambda end: datetime.fromtimestamp(end - 3600, BERLIN).replace(tzinfo=None) + timedelta(hours=1)], ids=["new-time", "old-time"])
def test_hourly_rows_keep_their_place_when_summer_time_ends(label):
    start, end = day_bounds("2026-10-25", BERLIN)
    rows = [f"{label(ts + 3600):%d.%m.%Y %H:%M};{n + 1}" for n, ts in enumerate(range(start, end, 3600))]
    db = Database(":memory:")
    run_import(db, "\n".join(["Zeit;PV-Erzeugung [kW]", *rows]).encode(), "tag.csv", BERLIN)
    booked = {r["ts"]: r["pv_w"] for r in db.query("SELECT ts, pv_w FROM samples")}
    assert booked == {ts: pytest.approx(((ts - start) // 3600 + 1) * 1000, abs=0.2) for ts in range(start, end, 300)}


# --- exports of different resolution ----------------------------------------------------------
DAILY = "Datum;PV-Erzeugung [kWh];Netzbezug [kWh]\n14.06.2026;42,5;2,3\n15.06.2026;40,0;2,0\n16.06.2026;39,0;1,9\n".encode()
MONTHLY = "Monat;PV-Erzeugung [kWh];Netzbezug [kWh]\n06.2026;950;60\n07.2026;990;50\n".encode()


def test_quarter_hours_replace_the_daily_value_of_a_whole_day():
    db = Database(":memory:")
    run_import(db, DAILY, "tage.csv", BERLIN)
    run_import(db, export(local("2026-06-15"), local("2026-06-16")), "tag.csv", BERLIN)
    assert days(db) == {"2026-06-14": (42500, 2300, "import"), "2026-06-15": expected_day("2026-06-15"), "2026-06-16": (39000, 1900, "import")}


def test_a_part_of_a_day_does_not_replace_its_daily_value():
    db = Database(":memory:")
    run_import(db, DAILY, "tage.csv", BERLIN)
    # a week that starts with the row "15.06.2026 00:00": the last quarter of an hour of the 14th
    run_import(db, export(local("2026-06-14T23:45"), local("2026-06-16")), "woche.csv", BERLIN)
    assert days(db)["2026-06-14"] == (42500, 2300, "import")


@pytest.mark.parametrize("hours, expected", [(6, (40000, 2000, "import")), (24, (28800, 2880, "live"))])
def test_measured_values_replace_a_daily_value_only_when_they_cover_the_day(hours, expected):
    """On the day of commissioning the export knows the whole day, Helio only the evening."""
    db = Database(":memory:")
    run_import(db, DAILY, "tage.csv", BERLIN)
    end = local("2026-06-16")
    for ts in range(end - hours * 3600, end, 300):
        write_sample(db, {"ts": ts, "pv_wh": 100.0, "import_wh": 10.0, "source": "live"})
        refresh_day(db, "2026-06-15", BERLIN)
    assert days(db)["2026-06-15"] == expected


def test_two_parts_of_a_day_add_up():
    morning, evening = (local("2026-06-15T06:00"), local("2026-06-15T10:00")), (local("2026-06-15T10:00"), local("2026-06-15T15:00"))
    db = Database(":memory:")
    for part in (morning, evening):
        run_import(db, export(*part), "teil.csv", BERLIN)
    assert days(db)["2026-06-15"][0] == pytest.approx(sum(kw(ts) * 250 for ts in range(morning[0], evening[1], INTERVAL)), abs=1)


def test_daily_values_replace_the_monthly_total():
    db = Database(":memory:")
    run_import(db, MONTHLY, "monate.csv", BERLIN)
    run_import(db, DAILY, "tage.csv", BERLIN)
    assert days(db) == {
        "2026-06-14": (42500, 2300, "import"), "2026-06-15": (40000, 2000, "import"), "2026-06-16": (39000, 1900, "import"),
        "2026-07-01": (990000, 50000, "import_month"),
    }


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="BUG HP-2: Monatswert und Intervall-Export desselben Monats werden addiert")
def test_quarter_hours_are_not_counted_on_top_of_the_monthly_total():
    db = Database(":memory:")
    run_import(db, MONTHLY, "monate.csv", BERLIN)
    run_import(db, export(local("2026-06-15"), local("2026-06-22")), "woche.csv", BERLIN)
    june = db.one("SELECT SUM(pv_wh) AS s FROM daily WHERE day LIKE '2026-06-%'")["s"]
    week = sum(kw(ts) * 250 for ts in range(local("2026-06-15"), local("2026-06-22"), INTERVAL))
    # either the monthly total stays, or the finer values replace it (as daily values do)
    assert june == pytest.approx(950_000, abs=1) or june == pytest.approx(week, abs=1)


# --- what the import says it did ------------------------------------------------------------------
def test_the_same_file_is_imported_once():
    db = Database(":memory:")
    assert run_import(db, DAILY, "tage.csv", BERLIN)["written"] == 3
    before = days(db)
    again = run_import(db, DAILY, "kopie.csv", BERLIN)
    assert again["already_imported"] and "written" not in again and days(db) == before
    assert [r["rows"] for r in db.query("SELECT rows FROM imports")] == [3]


def test_a_file_without_any_effect_is_not_reported_as_imported():
    """Everything in it was measured already; once those rows are gone, the same file must work."""
    first, last = local("2026-06-15"), local("2026-06-16")
    db = Database(":memory:")
    for ts in range(first, last, 300):
        write_sample(db, {"ts": ts, "pv_wh": 1.0, "load_wh": 1.0, "source": "live"})
    refresh_day(db, "2026-06-15", BERLIN)
    info = run_import(db, export(first, last), "tag.csv", BERLIN)
    assert days(db)["2026-06-15"][0] == 288 and db.one("SELECT COUNT(*) AS n FROM samples WHERE source='import'")["n"] == 0
    for table in ("samples", "daily"):
        db.execute(f"DELETE FROM {table}")
    again = run_import(db, export(first, last), "tag.csv", BERLIN)
    assert (info["written"], bool(again["already_imported"]), days(db)) == (0, False, {"2026-06-15": expected_day("2026-06-15")})


@pytest.mark.parametrize("header", ["Datum;PV-Erzeugung [kW];Netzbezug [kW]", "Zeitraum;PV-Leistung [kW] / Musteranlage;Leistung Netzbezug [kW] / Musteranlage"], ids=["classic", "ennexOS"])
def test_average_power_of_a_day_is_not_its_energy(header):
    """1.75 kW on average are 42 kWh a day; refusing the file is fine as well."""
    db = Database(":memory:")
    try:
        run_import(db, f"{header}\n15.06.2026;1,75;0,1\n16.06.2026;1,5;0,2\n".encode(), "tage.csv", BERLIN)
    except importer.ImportError_:
        return
    assert days(db) == {"2026-06-15": (42000, 2400, "import"), "2026-06-16": (36000, 4800, "import")}


def test_average_power_of_a_month_is_not_its_energy():
    db = Database(":memory:")
    run_import(db, "Monat;PV-Erzeugung [kW]\n03.2026;1,0\n".encode(), "monate.csv", BERLIN)
    assert days(db) == {"2026-03-01": (743_000, 0, "import_month")}  # 31 days, one hour less


# --- empty cells -------------------------------------------------------------------------------
def test_an_empty_daily_row_leaves_the_monthly_total():
    db = Database(":memory:")
    run_import(db, MONTHLY, "monate.csv", BERLIN)
    run_import(db, "Datum;PV-Erzeugung [kWh];Netzbezug [kWh]\n30.05.2026;38,0;1,0\n01.07.2026;;\n".encode(), "tage.csv", BERLIN)
    assert days(db)["2026-05-30"] == (38000, 1000, "import")
    assert days(db).get("2026-07-01") == (990000, 50000, "import_month")


def recording_with_a_gap(first, back):
    """300 W from the grid, ten minutes recorded before and after a gap that the counters fill."""
    db = Database(":memory:")
    acc = Accumulator(db, BERLIN)
    for start in (first, back):
        for ts in range(start, start + 600, 5):
            acc.add(ts, {
                "pv_w": 0, "load_w": 300, "import_w": 300, "export_w": 0, "bat_charge_w": 0, "bat_discharge_w": 0, "ev_w": 0, "soc": None,
                "inverters": {}, "counters": {"grid_import_total_wh": 1000 + (ts - first) * 300 / 3600, "grid_export_total_wh": 0.0}})
    acc.flush()
    return db


def test_empty_cells_do_not_replace_the_estimate():
    first, back = local("2026-06-01T02:00"), local("2026-06-01T05:00")
    db = recording_with_a_gap(first, back)
    assert days(db)["2026-06-01"][1] == pytest.approx(950, abs=2)
    blank = [f"{datetime.fromtimestamp(ts, BERLIN):%d.%m.%Y %H:%M};;" for ts in range(first + 900, back + 1, 900)]
    run_import(db, "\n".join([HEADER, *blank]).encode(), "leer.csv", BERLIN)
    assert days(db)["2026-06-01"][1] == pytest.approx(950, abs=2)


def test_real_values_replace_the_estimate():
    first, back = local("2026-06-01T02:00"), local("2026-06-01T05:00")
    db = recording_with_a_gap(first, back)
    run_import(db, export(local("2026-06-01T02:15"), local("2026-06-01T05:00")), "tag.csv", BERLIN)
    sources = {r["source"]: r["n"] for r in db.query("SELECT source, COUNT(*) AS n FROM samples GROUP BY source")}
    # five minutes at the edge of the gap are not in the export and stay estimated
    assert sources == {"live": 4, "import": 33, "estimate": 1}
