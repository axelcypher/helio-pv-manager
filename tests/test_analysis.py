import asyncio
import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from helio.analysis import (
    DE_MONTH_SHARE, Analysis, ChannelRecorder, fetch_expected, fetch_forecast, planes, plane_key,
)
from helio.db import Database
from helio.timeutil import day_bounds
from helio.validation import Invalid, check_roofs, check_setting

TZ = ZoneInfo("Europe/Berlin")
SITE = {"pv_kwp": 10.0, "battery_kwh": 10.0, "lat": 52.0, "lon": 10.0}
ROOFS = [
    {"id": "sued", "name": "Süd", "inputs": ["a:A"], "kwp": 6.0, "orientation": "Süd", "tilt": 35},
    {"id": "ost", "name": "Ost", "inputs": ["a:B"], "kwp": 4.0, "orientation": "Nordost"},
    {"id": "ohne", "name": "Ohne kWp", "inputs": ["b:A"]},
]


def settings(site=SITE, roofs=ROOFS):
    return {"site": site, "roofs": roofs}.get


def daily(db, day, **kw):
    cols = ["day", *kw]
    db.execute(f"INSERT INTO daily ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})", (day, *kw.values()))


def test_planes_use_roofs_with_kwp_and_fall_back_to_the_plant():
    p = planes(SITE, ROOFS)
    assert [(x["id"], x["kwp"], x["tilt"], x["azimuth"]) for x in p] == [("sued", 6.0, 35, 0), ("ost", 4.0, 30, -135)]
    assert planes(SITE, [{"id": "x", "inputs": ["a:A"]}]) == [{"id": "anlage", "kwp": 10.0, "tilt": 30, "azimuth": 0}]
    assert plane_key(SITE, ROOFS) != plane_key({**SITE, "lat": 52.0}, ROOFS)


def test_expected_falls_back_to_typical_distribution_without_location():
    db = Database(":memory:")
    a = Analysis(db, TZ, settings(site={"pv_kwp": 10.0}))
    e = a.expected()
    assert e["source"] == "typical" and e["missing_location"]
    assert abs(sum(e["monthly_kwh"]) - 10 * 950) < 1  # 10 kWp of roofs with kWp
    assert sum(DE_MONTH_SHARE) == 100


def test_compare_groups_months_per_year():
    db = Database(":memory:")
    daily(db, "2025-06-01", pv_wh=50000)
    daily(db, "2025-06-02", pv_wh=40000)
    daily(db, "2026-06-01", pv_wh=30000)
    c = Analysis(db, TZ, settings()).compare()
    assert c["years"]["2025"][5] == 90000 and c["days"]["2025"][5] == 2
    assert c["years"]["2026"][5] == 30000 and c["years"]["2026"][0] == 0


def test_battery_cycles_efficiency_and_full_days():
    db = Database(":memory:")
    for i in range(10):
        daily(db, f"2026-06-{i + 1:02d}", bat_charge_wh=5000, bat_discharge_wh=4500, soc_min=8 if i == 0 else 30, soc_max=100 if i < 4 else 90)
    b = Analysis(db, TZ, settings()).battery("2026-06-01", "2026-07-01", "day")
    assert b["cycles"] == 4.5  # 45 kWh out of a 10 kWh battery
    assert b["efficiency"] == 0.9
    assert b["full_days"] == 4 and b["empty_days"] == 1
    assert len(b["buckets"]) == 10 and b["buckets"][0]["cycles"] == 0.45
    # too few days: no efficiency (the state of charge at the ends distorts it)
    assert Analysis(db, TZ, settings()).battery("2026-06-01", "2026-06-04", "day")["efficiency"] is None


def test_consumption_base_load_profile_and_weekdays():
    db = Database(":memory:")
    start, _ = day_bounds("2026-06-01", TZ)  # a Monday
    for i in range(288):
        ts = start + i * 300
        hour = datetime.fromtimestamp(ts, TZ).hour
        load = 250 if 1 <= hour < 5 else 800
        db.execute("INSERT INTO samples (ts, load_w, pv_w, source) VALUES (?,?,?,'live')", (ts, load, 0))
    daily(db, "2026-06-01", load_wh=12000)
    daily(db, "2026-06-02", load_wh=8000)
    c = Analysis(db, TZ, settings()).consumption("2026-06-01", "2026-07-01")
    assert c["base_load_w"] == 250 and c["base_wh_per_year"] == 250 * 8760
    assert c["profile"][2]["load_w"] == 250 and c["profile"][12]["load_w"] == 800
    assert c["weekday_wh"][0] == 12000 and c["weekday_wh"][1] == 8000 and c["weekday_wh"][6] is None


def test_channel_recorder_averages_per_bucket_and_skips_counters():
    db = Database(":memory:")
    rec = ChannelRecorder(db, "sim")
    t0 = 1_800_000_000 - 1_800_000_000 % 300
    rec.add(t0 + 10, [("a", {"dc_voltage_a_v": 400.0, "total_wh": 1e6, "status": "Ok", "online": True}), ("b", None)])
    rec.add(t0 + 20, [("a", {"dc_voltage_a_v": 410.0})])
    rec.add(t0 + 310, [("a", {"dc_voltage_a_v": 300.0})])  # next bucket: the first is written
    rows = db.query("SELECT * FROM channel_samples")
    assert [(r["ts"], r["device"], r["channel"], r["value"], r["source"]) for r in rows] == [(t0, "a", "dc_voltage_a_v", 405.0, "sim")]
    a = Analysis(db, TZ, settings())
    assert a.channels() == [{"device": "a", "channel": "dc_voltage_a_v"}]
    assert a.channel_series("a", ["dc_voltage_a_v"], t0, t0 + 600) == {"dc_voltage_a_v": [[t0, 405.0]]}


def _transport(calls):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.url.params))
        if "PVcalc" in request.url.path:
            kwp = float(request.url.params["peakpower"])
            return httpx.Response(200, json={"outputs": {"monthly": {"fixed": [{"month": m, "E_m": 10 * kwp * m} for m in range(1, 13)]}}})
        now = datetime.now(ZoneInfo("UTC")).replace(minute=0, second=0, microsecond=0)
        times = [(now + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in range(3)]
        return httpx.Response(200, json={"hourly": {"time": times, "global_tilted_irradiance": [500, None, 1000]}})
    return httpx.MockTransport(handler)


def test_fetch_expected_sums_planes_and_is_used_while_planes_unchanged():
    db = Database(":memory:")
    calls = []

    async def run():
        async with httpx.AsyncClient(transport=_transport(calls)) as client:
            return await fetch_expected(db, SITE, ROOFS, client)

    r = asyncio.run(run())
    assert r["monthly_kwh"][0] == 100.0  # 10 × (6 + 4) kWp × month 1
    assert [c["aspect"] for c in calls] == ["0", "-135"] and calls[0]["angle"] == "35"
    a = Analysis(db, TZ, settings())
    assert a.expected()["source"] == "pvgis"
    # a changed roof makes the cached result stale
    assert Analysis(db, TZ, settings(roofs=[{**ROOFS[0], "kwp": 7.0}])).expected()["source"] == "typical"


def test_fetch_forecast_converts_irradiance_to_power():
    db = Database(":memory:")
    calls = []

    async def run():
        async with httpx.AsyncClient(transport=_transport(calls)) as client:
            return await fetch_forecast(db, SITE, ROOFS, TZ, client)

    r = asyncio.run(run())
    # 500 W/m² on 10 kWp at a performance ratio of 0.85; the missing hour is left out
    assert r["hourly"][0][1] == round(500 * 10 * 0.85)
    assert len(r["hourly"]) == 2
    assert sum(r["days_wh"].values()) == round(500 * 10 * 0.85) + round(1000 * 10 * 0.85)
    f = Analysis(db, TZ, settings()).forecast()
    assert f["available"]
    assert Analysis(db, TZ, settings(site={"pv_kwp": 10})).forecast() == {"available": False, "reason": "location"}


def test_validation_of_tilt_orientation_and_location():
    check_roofs([{"id": "x", "name": "X", "inputs": ["a:A"], "tilt": 45, "orientation": "Nordwest"}])
    for bad in ({"tilt": 95}, {"orientation": "Oben"}):
        try:
            check_roofs([{"id": "x", "name": "X", "inputs": ["a:A"], **bad}])
            raise AssertionError(bad)
        except Invalid:
            pass


def test_base_load_leaves_out_night_charging_and_serials_are_no_channel():
    db = Database(":memory:")
    start, _ = day_bounds("2026-06-01", TZ)
    for i in range(288):
        ts = start + i * 300
        hour = datetime.fromtimestamp(ts, TZ).hour
        ev = 11000 if 1 <= hour < 5 else 0
        db.execute("INSERT INTO samples (ts, load_w, pv_w, ev_w, source) VALUES (?,?,?,?,'live')", (ts, 300 + ev, 0, ev))
    assert Analysis(db, TZ, settings()).consumption("2026-06-01", "2026-06-02")["base_load_w"] == 300
    assert ChannelRecorder.values([("m", {"serial": 1234567, "grid_voltage_v": 230.0})]) == {("m", "grid_voltage_v"): 230.0}


def test_no_pvgis_request_without_any_kwp():
    db = Database(":memory:")
    calls = []

    async def run():
        async with httpx.AsyncClient(transport=_transport(calls)) as client:
            return await fetch_expected(db, {"lat": 52.0, "lon": 10.0}, [], client)

    try:
        asyncio.run(run())
        raise AssertionError("expected an error")
    except ValueError:
        pass
    assert calls == []


def test_consumption_total_reads_the_last_year_up_to_yesterday():
    db = Database(":memory:")
    yesterday = (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
    start, _ = day_bounds(yesterday, TZ)
    for i in range(12):
        db.execute("INSERT INTO samples (ts, load_w, pv_w, source) VALUES (?,?,?,'live')", (start + 3600 + i * 300, 280, 0))
    a = Analysis(db, TZ, settings())
    c = a.consumption("1970-01-02", "2200-01-01")
    assert c["base_load_w"] == 280
    assert a.consumption("1970-01-02", "2200-01-01") is c  # cached until a new row comes in
    assert Analysis(db, TZ, settings()).forecast()["reason"] in ("pending", "location")
