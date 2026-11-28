from zoneinfo import ZoneInfo

import pytest

from sonnenwerk.db import Database
from sonnenwerk.importer import ImportError_, run_import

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
    assert info["written"] == 2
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
