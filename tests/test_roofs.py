import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from helio.db import Database
from helio.energy import Accumulator, pv_inputs, write_inputs
from helio.stats import Stats
from helio.validation import Invalid, check_roofs

from test_api import make

TZ = ZoneInfo("Europe/Berlin")


def test_pv_inputs_skip_offline_and_clamp():
    snap = {"inverters": {
        "a": {"online": True, "values": {"dc_power_a_w": 1200.0, "dc_power_b_w": -5.0}},
        "b": {"online": False, "values": {"dc_power_a_w": 900.0}},
    }}
    assert pv_inputs(snap) == {"a:A": 1200.0, "a:B": 0.0}


def test_accumulator_books_energy_per_input():
    db = Database(":memory:")
    acc = Accumulator(db, TZ)
    t0 = 1_800_000_000 - 1_800_000_000 % 300
    for i in range(0, 61):
        s = {"pv_w": 3000, "load_w": 3000, "import_w": 0, "export_w": 0, "bat_charge_w": 0, "bat_discharge_w": 0, "ev_w": 0, "soc": 50,
             "inverters": {"x": {"power_w": 3000, "online": True, "values": {"dc_power_a_w": 2000.0, "dc_power_b_w": 1000.0}}},
             "counters": {}}
        acc.add(t0 + i * 5, s)
    rows = {r["input"]: r for r in db.query("SELECT * FROM input_samples")}
    assert set(rows) == {"x:A", "x:B"}
    assert abs(rows["x:A"]["energy_wh"] - 2000 * 295 / 3600) < 1
    assert abs(rows["x:B"]["energy_wh"] - 1000 * 295 / 3600) < 1
    days = {r["input"]: r["energy_wh"] for r in db.query("SELECT * FROM input_daily")}
    assert abs(days["x:A"] - 2 * days["x:B"]) < 1


def test_orientation_from_time_of_day():
    db = Database(":memory:")
    day = datetime.fromtimestamp(time.time() - 86400, TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    for h in range(6, 20):
        ts = int(day.replace(hour=h).timestamp())
        sun = max(0.0, 1 - abs(h - 13) / 7)
        write_inputs(db, ts, {
            "e:A": (500 * max(0.0, 1 - abs(h - 10) / 4), None),
            "s:A": (500 * sun, None),
            "w:A": (500 * max(0.0, 1 - abs(h - 16) / 4), None),
        })
    guess = Stats(db, TZ, lambda: {}).input_orientation()
    assert guess["e:A"]["orientation"] == "Ost"
    assert guess["s:A"]["orientation"] == "Süd"
    assert guess["w:A"]["orientation"] == "West"


OK = {"id": "a", "name": "A", "inputs": ["sb30:A"]}


@pytest.mark.parametrize("roofs", [
    "x",
    [{**OK, "evil": 1}],
    [OK, {**OK, "name": "B", "inputs": ["sb30:B"]}],  # duplicate id
    [{**OK, "name": " "}],
    [{**OK, "inputs": []}],
    [{**OK, "inputs": ["sb30:C"]}],
    [OK, {**OK, "id": "b"}],  # same input twice
    [{**OK, "kwp": 500}],
    [{**OK, "kwp": "5"}],
    [{**OK, "orientation": "Oben"}],
    [{**OK, "inputs": ["xx:A"]}],  # unknown device
    [{**OK, "id": f"r{i}", "inputs": [f"sb30:{'AB'[i % 2]}"]} for i in range(13)],
])
def test_check_roofs_rejects(roofs):
    with pytest.raises(Invalid):
        check_roofs(roofs, {"sb30", "sb40", "stp80"})


def test_check_roofs_accepts_full_entry():
    check_roofs([{**OK, "kwp": 6.2, "orientation": "Ost"}, {"id": "b", "name": "B", "inputs": ["sb40:A", "sb40:B"], "kwp": None, "orientation": None}], {"sb30", "sb40"})


@pytest.mark.parametrize("value,ok", [("2020-05-04", True), ("2020-13-45", False), ("04.05.2020", False), ("", True)])
def test_site_commissioned_date(tmp_path, value, ok):
    with make(tmp_path) as c:
        assert (c.put("/api/settings/site", json={"commissioned": value}).status_code == 200) is ok


def test_roof_overview_auto_areas_do_not_clash():
    from helio.app import roof_overview

    class Eng:
        zone = TZ
        live = {"inverters": {"sb30": {"name": "SB", "online": True, "values": {"dc_power_a_w": 1000.0, "dc_power_b_w": 500.0, "dc_voltage_a_v": 361.27}}}}
        stats = Stats(Database(":memory:"), TZ, lambda: {})

    r = roof_overview(Eng(), {"roofs": [{"id": "sb30-a", "name": "Ost", "inputs": ["sb30:B"]}]})
    ids = [a["id"] for a in r["areas"]]
    assert len(ids) == len(set(ids)) and "auto-sb30-a" in ids
    assert r["areas"][0]["power_w"] == 500.0
    assert r["inputs"][0]["voltage_v"] == 361.3


def test_roofs_api_roundtrip(tmp_path):
    with make(tmp_path) as c:
        ok = [{"id": "ost", "name": "Dach Ost", "inputs": ["sb30:A", "stp80:B"], "kwp": 6.2, "orientation": "Ost"}]
        assert c.put("/api/settings/roofs", json=ok).status_code == 200
        assert c.get("/api/settings").json()["settings"]["roofs"] == ok
        assert c.put("/api/settings/roofs", json=[{"id": "x", "name": "X", "inputs": ["<script>:A"]}]).status_code == 400
        assert c.put("/api/settings/roofs", json=[{"id": "x", "name": "X", "inputs": ["nope:A"]}]).status_code == 400
        r = c.get("/api/roofs").json()
        assert r["configured"] is True and r["areas"][0]["name"] == "Dach Ost"


def test_flow_view_and_buildings_roundtrip(tmp_path):
    with make(tmp_path) as c:
        assert c.get("/api/settings").json()["settings"]["flow"]["view"] == "icons"
        flow = {"view": "house", "buildings": [{"id": "gh", "name": "Anbau", "tile": "gartenhaus"}, {"id": "hh", "name": "Haus", "tile": "modul"}]}
        assert c.put("/api/settings/flow", json=flow).status_code == 200
        assert c.get("/api/settings").json()["settings"]["flow"] == flow
        roofs = [{"id": "w", "name": "West", "inputs": ["sb30:A"], "building": "gh"}]
        assert c.put("/api/settings/roofs", json=roofs).status_code == 200
        r = c.get("/api/roofs").json()
        assert r["flow"]["view"] == "house" and r["areas"][0]["building"] == "gh"
        for bad in ({"view": "3d"}, {"buildings": [{"id": "a", "name": "A", "tile": "burg"}]},
                    {"buildings": [{"id": "a", "name": "A", "tile": "modul"}] * 2},
                    {"buildings": [{"id": f"b{i}", "name": "B", "tile": "modul"} for i in range(5)]}):
            assert c.put("/api/settings/flow", json=bad).status_code == 400
        assert c.put("/api/settings/roofs", json=[{**roofs[0], "building": "<b>"}]).status_code == 400


@pytest.mark.parametrize("bad", [
    {"buildings": [{"id": "a", "name": "", "tile": "modul"}]},
    {"buildings": [{"id": "a", "name": "x" * 41, "tile": "modul"}]},
    {"buildings": ["a"]},
    {"buildings": [{"id": "a", "name": "A", "tile": "modul", "color": "red"}]},
    {"buildings": [{"id": 5, "name": "A", "tile": "modul"}]},
    {"buildings": "a"},
    {"theme": "x"},
])
def test_check_flow_rejects(bad):
    from helio.validation import check_flow
    with pytest.raises(Invalid):
        check_flow(bad)


def test_gaps_past_day_reports_end_of_recording():
    db = Database(":memory:")
    st = Stats(db, TZ, lambda: {})
    start = int(datetime(2026, 11, 2, tzinfo=TZ).timestamp())
    for ts in range(start, start + 10 * 3600, 300):
        db.execute("INSERT INTO samples (ts) VALUES (?)", (ts,))
    gaps = st.gaps("2026-11-02")
    assert gaps and gaps[-1][1] == start + 24 * 3600


def test_site_location_may_stay_empty():
    from helio.config import Config
    from helio.settings import defaults
    from helio.validation import Invalid, check_setting

    d = defaults(Config(simulation=False))
    assert d["site"]["lat"] is None and d["site"]["name"] == "" and d["devices"][0]["host"] == ""
    check_setting("site", {**d["site"]}, d)  # neutral defaults are valid as they are
    check_setting("site", {**d["site"], "lat": 50.0, "lon": 8.0, "commissioned": "2020-01-31"}, d)
    for bad in ({"lat": 50.0, "lon": None}, {"lat": True, "lon": 8.0}, {"lat": "50", "lon": 8.0}):
        with pytest.raises(Invalid):
            check_setting("site", {**d["site"], **bad}, d)
