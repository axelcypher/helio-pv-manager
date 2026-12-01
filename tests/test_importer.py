from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from helio.db import Database
from helio.importer import ImportError_, run_import

TZ = ZoneInfo("Europe/Berlin")

DAY_CSV = """sep=;
Version CSV1|Tool SI4.0|Linebreaks CR/LF|Delimiter semicolon|Decimalpoint comma|Precision 3
;PV-Erzeugung [kWh];Netzeinspeisung [kWh];Netzbezug [kWh];Gesamtverbrauch [kWh];Batterieladung [kWh];Batterieentladung [kWh];Autarkiequote [%]
01.06.2026;42,5;20,1;2,3;18,4;6,0;5,7;88
02.06.2026;38,0;15,2;3,0;20,1;5,5;5,0;85
""".encode()

INTERVAL_CSV = """Datum;Uhrzeit;PV-Erzeugung [kW];Netzbezug [kW];Netzeinspeisung [kW];Ladezustand [%]
01.06.2026;12:05;6,000;0,000;3,000;80
01.06.2026;12:10;6,000;0,000;3,000;81
01.06.2026;12:15;5,400;0,100;2,000;81
""".encode()


def test_daily_import_is_idempotent():
    db = Database(":memory:")
    info = run_import(db, DAY_CSV, "juni.csv", TZ, commit=False)
    assert info["kind"] == "day"
    fields = {c["field"] for c in info["columns"]}
    assert {"pv", "export", "import", "load", "bat_charge", "bat_discharge"} <= fields
    info = run_import(db, DAY_CSV, "juni.csv", TZ)
    row = db.one("SELECT * FROM daily WHERE day='2026-06-01'")
    assert row["pv_wh"] == 42500 and row["import_wh"] == 2300 and row["source"] == "import"
    again = run_import(db, DAY_CSV, "juni.csv", TZ)
    assert again["already_imported"] and "written" not in again


def test_interval_import_spreads_power():
    db = Database(":memory:")
    info = run_import(db, INTERVAL_CSV, "tag.csv", TZ)
    assert info["kind"] == "interval" and info["written"] == 3
    rows = db.query("SELECT * FROM samples ORDER BY ts")
    assert len(rows) == 3
    assert rows[0]["pv_wh"] == pytest.approx(500)  # 6 kW for 5 min
    assert rows[0]["soc"] == 80
    day = db.one("SELECT * FROM daily")
    assert day["pv_wh"] == pytest.approx(500 + 500 + 450)


def test_measured_data_is_not_overwritten():
    db = Database(":memory:")
    db.execute("INSERT INTO daily (day, pv_wh, source) VALUES ('2026-06-01', 1234, 'live')")
    run_import(db, DAY_CSV, "juni.csv", TZ)
    assert db.one("SELECT pv_wh FROM daily WHERE day='2026-06-01'")["pv_wh"] == 1234


def test_garbage_is_refused():
    with pytest.raises(ImportError_):
        run_import(Database(":memory:"), b"hallo;welt\n1;2\n", "x.csv", TZ, commit=False)


def test_direct_consumption_is_not_load():
    csv_ = """Datum;PV-Erzeugung [kWh];Direktverbrauch [kWh];Gesamtverbrauch [kWh];Batterieentladung [kWh];Batterieladung [kWh]
01.06.2026;42,5;10,0;18,4;5,7;6,0
""".encode()
    info = run_import(Database(":memory:"), csv_, "x.csv", TZ, commit=False)
    by_field = {c["field"]: c["header"] for c in info["columns"]}
    assert by_field["load"].startswith("Gesamtverbrauch")
    assert by_field["self"].startswith("Direktverbrauch")
    assert by_field["bat_charge"].startswith("Batterieladung")


def test_german_thousands_and_midnight():
    csv_ = """Datum;Uhrzeit;PV-Erzeugung [Wh];Netzbezug [Wh]
01.06.2026;23:55;1.234;0
01.06.2026;24:00;1.000;0
""".encode()
    db = Database(":memory:")
    run_import(db, csv_, "x.csv", TZ)
    rows = db.query("SELECT ts, pv_wh FROM samples ORDER BY ts")
    assert [r["pv_wh"] for r in rows] == [1234, 1000]
    assert rows[1]["ts"] - rows[0]["ts"] == 300  # 24:00 is the last interval of the day


def test_dst_repeated_hour_is_kept():
    lines = ["Datum;Uhrzeit;PV-Erzeugung [Wh];Netzbezug [Wh]"]
    seq = ["01:45", "02:00", "02:15", "02:30", "02:45", "03:00", "02:15", "02:30", "02:45", "03:00", "03:15"]
    for t in seq:
        lines.append(f"25.10.2026;{t};100;1")
    db = Database(":memory:")
    run_import(db, "\n".join(lines).encode(), "dst.csv", TZ)
    total = db.one("SELECT SUM(pv_wh) AS s FROM samples")["s"]
    assert total == pytest.approx(100 * len(seq), abs=0.5)


def test_month_import_does_not_double_count_days():
    db = Database(":memory:")
    run_import(db, DAY_CSV, "juni-tage.csv", TZ)
    month_csv = """Monat;PV-Erzeugung [kWh];Gesamtverbrauch [kWh]
06.2026;900;500
07.2026;950;520
""".encode()
    run_import(db, month_csv, "monate.csv", TZ)
    june = db.one("SELECT SUM(pv_wh) AS s FROM daily WHERE day LIKE '2026-06-%'")["s"]
    assert june == pytest.approx(80500)  # only the two imported days, month total skipped
    july = db.one("SELECT pv_wh, source FROM daily WHERE day='2026-07-01'")
    assert july["pv_wh"] == 950000 and july["source"] == "import_month"


FIXTURE = Path(__file__).parent / "fixtures" / "ennexos_analyse_pro_woche.csv"
INVERTERS = {"sb30": "Sunny Boy 3.0", "sb40": "Sunny Boy 4.0", "stp80": "Sunny Tripower 8.0 SE"}


def test_ennexos_analyse_pro_week():
    """Sunny Portal (ennexOS) "Analyse Pro" week export: "<measure> [kW] / <device>" columns,
    plant and Home Manager grid values twice, per-inverter power, battery at the hybrid."""
    db = Database(":memory:")
    content = FIXTURE.read_bytes()
    info = run_import(db, content, FIXTURE.name, TZ, commit=False, inverters=INVERTERS)
    assert info["format"] == "ennexos" and info["kind"] == "interval" and info["plant"] == "Musteranlage"
    fields = {c["field"]: c for c in info["columns"]}
    assert fields["pv"]["header"] == "Leistung [kW] / Musteranlage"
    assert fields["import"]["header"].endswith("/ Musteranlage") and fields["export"]["header"].endswith("/ Musteranlage")
    assert {"bat_charge", "bat_discharge", "soc"} <= set(fields)
    assert info["inverters"] == ["sb30", "sb40", "stp80"]
    assert any("Home Manager" in h for h in info["ignored"])  # grid values not counted twice
    info = run_import(db, content, FIXTURE.name, TZ, inverters=INVERTERS)
    assert info["written"] == info["rows"]
    day = db.one("SELECT * FROM daily WHERE day='2026-11-18'")
    raw = [r.split(";") for r in content.decode("utf-8-sig").splitlines() if r.startswith('"18.11.2026') and not r.startswith('"18.11.2026 00:00')]
    raw += [r.split(";") for r in content.decode("utf-8-sig").splitlines() if r.startswith('"19.11.2026 00:00')]
    kw = lambda row, i: float(row[i].strip('"').replace(",", "."))  # noqa: E731
    assert day["pv_wh"] == pytest.approx(sum(kw(r, 1) for r in raw) * 250, abs=1)
    assert day["import_wh"] == pytest.approx(sum(kw(r, 2) for r in raw) * 250, abs=1)
    assert day["bat_discharge_wh"] == pytest.approx(sum(kw(r, 10) for r in raw) * 250, abs=1)
    assert day["source"] == "import" and day["soc_max"] > day["soc_min"]
    inv = {r["device"]: r["energy_wh"] for r in db.query("SELECT device, energy_wh FROM inverter_daily WHERE day='2026-11-18'")}
    assert set(inv) == {"sb30", "sb40", "stp80"}
    assert sum(inv.values()) == pytest.approx(day["pv_wh"], rel=0.02)
    # a later export of an overlapping week (another file) replaces, never adds
    again = run_import(db, content.replace(b"Export Datum", b"Export-Datum"), "neu.csv", TZ, inverters=INVERTERS)
    assert again["written"] == info["written"]
    assert db.one("SELECT pv_wh FROM daily WHERE day='2026-11-18'")["pv_wh"] == pytest.approx(day["pv_wh"])


def test_unknown_inverter_gets_a_stable_id():
    info = run_import(Database(":memory:"), FIXTURE.read_bytes(), "x.csv", TZ, commit=False, inverters={})
    assert info["inverters"] == ["sb30", "sb40", "stp80"]


def test_midnight_as_24_00_in_one_column():
    csv = "Zeit;PV-Erzeugung [kW]\n01.06.2026 23:55;1,2\n01.06.2026 24:00;1,2\n".encode()
    db = Database(":memory:")
    info = run_import(db, csv, "x.csv", TZ)
    assert info["last"] == "2026-06-02 00:00:00"


def test_interval_still_running_is_not_imported(monkeypatch):
    """The live recording books the open interval when it closes: an import row there
    would be counted on top of it."""
    from datetime import datetime

    from helio import importer

    # "now" is 01.06.2026 12:12 local: the interval 12:10-12:15 is still open
    now = datetime(2026, 6, 1, 12, 12, tzinfo=TZ).timestamp()
    monkeypatch.setattr(importer.time, "time", lambda: now)
    db = Database(":memory:")
    info = run_import(db, INTERVAL_CSV, "tag.csv", TZ)
    rows = db.query("SELECT ts FROM samples ORDER BY ts")
    assert [r["ts"] for r in rows] == [int(datetime(2026, 6, 1, h, m, tzinfo=TZ).timestamp()) for h, m in ((12, 0), (12, 5))]
