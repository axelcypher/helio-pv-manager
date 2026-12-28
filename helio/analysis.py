"""Analysis views beyond the energy balance: year comparison, expected yield, battery,
consumption, the yield forecast and free charts of recorded measurements (Analyse Pro).

External services, both free and without an account:
- PVGIS (EU Joint Research Centre) for the expected monthly yield of each roof area,
- Open-Meteo for the irradiance forecast on each roof area's plane.
Both need the site's coordinates (settings: site.lat / site.lon); without them the
expected yield falls back to a typical German distribution and there is no forecast.
"""

from __future__ import annotations

import asyncio
import json
import logging
import statistics
import time
from datetime import date, datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import httpx

from .db import Database
from .months import month_days, rest_rows
from .timeutil import BUCKET, day_bounds, local_day

log = logging.getLogger(__name__)

PVGIS_URL = "https://re.jrc.ec.europa.eu/api/v5_3/PVcalc"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
USER_AGENT = "helio/0.1"

# share of the annual yield per month for a south-facing plant in Germany (sums to 100)
DE_MONTH_SHARE = (2.5, 4.5, 8.0, 11.0, 13.5, 14.0, 14.0, 12.0, 9.0, 6.5, 3.0, 2.0)
DE_SPECIFIC_YIELD = 950.0  # kWh per kWp and year, German average
DEFAULT_TILT = 30
PERFORMANCE_RATIO = 0.85  # losses from irradiance on the panel to AC (heat, wiring, inverter)
# azimuth as PVGIS and Open-Meteo count it: 0 = south, -90 = east, 90 = west
AZIMUTH = {"Süd": 0, "Südost": -45, "Ost": -90, "Nordost": -135, "Nord": 180, "Nordwest": 135, "West": 90, "Südwest": 45}

# measurements kept for the free charts: numeric device values, not counters, codes or
# timestamps (helio-obd reports soc_time next to soc)
_SKIP_SUFFIX = ("_wh", "_code", "_total", "_time")
_SKIP_KEYS = {"serial", "status", "unit_id", "susy_id"}
CHANNEL_DAYS = 90  # device channels are kept at most this long (channels × 288 rows a day)


class NoPlanes(ValueError):
    """No roof area and no plant with kWp: nothing to ask the services about."""


def _short_error(exc: Exception) -> str:
    """An error for the UI without proxy or URL details."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return "Zeitüberschreitung"
    if isinstance(exc, httpx.HTTPError):
        return "nicht erreichbar"
    if isinstance(exc, NoPlanes):
        return str(exc)
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "ungültige Antwort"
    return type(exc).__name__


def _meta_get(db: Database, key: str) -> Any:
    row = db.one("SELECT value FROM meta WHERE key=?", (key,))
    if not row or not row["value"]:
        return None
    try:
        return json.loads(row["value"])
    except ValueError:
        return None


def _meta_put(db: Database, key: str, value: Any) -> None:
    db.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value, separators=(",", ":"))),
    )


def planes(site: dict[str, Any], roofs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The panel planes to model: every roof area with kWp, else the whole plant facing south."""
    out = []
    for r in roofs or []:
        kwp = r.get("kwp")
        if not kwp:
            continue
        out.append({
            "id": r["id"], "kwp": float(kwp),
            "tilt": int(r.get("tilt") if r.get("tilt") is not None else DEFAULT_TILT),
            "azimuth": AZIMUTH.get(r.get("orientation") or "Süd", 0),
        })
    if not out and site.get("pv_kwp"):
        out.append({"id": "anlage", "kwp": float(site["pv_kwp"]), "tilt": DEFAULT_TILT, "azimuth": 0})
    return out


def plane_key(site: dict[str, Any], roofs: list[dict[str, Any]]) -> str:
    """Changes whenever the location or a plane changes, so cached results are refetched."""
    return json.dumps([round(float(site.get("lat") or 0), 3), round(float(site.get("lon") or 0), 3), planes(site, roofs)], sort_keys=True)


def has_location(site: dict[str, Any]) -> bool:
    return site.get("lat") is not None and site.get("lon") is not None


# --- external fetches (run by the leader, results kept in meta for every replica) --------
async def fetch_expected(db: Database, site: dict[str, Any], roofs: list[dict[str, Any]], client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Expected monthly yield from PVGIS, summed over the planes; kWh per month."""
    monthly = [0.0] * 12
    own = client is None
    client = client or httpx.AsyncClient(timeout=30, headers={"User-Agent": USER_AGENT})
    if not planes(site, roofs):
        raise NoPlanes("keine Dachfläche mit kWp")
    try:
        for p in planes(site, roofs):
            params = {
                "lat": site["lat"], "lon": site["lon"], "peakpower": p["kwp"], "loss": 14,
                "angle": p["tilt"], "aspect": p["azimuth"], "outputformat": "json",
            }
            # PVGIS drops a request now and then: one more try before the whole fetch fails
            try:
                r = await client.get(PVGIS_URL, params=params)
                r.raise_for_status()
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                    raise
                await asyncio.sleep(2)
                r = await client.get(PVGIS_URL, params=params)
                r.raise_for_status()
            for m in r.json()["outputs"]["monthly"]["fixed"]:
                monthly[int(m["month"]) - 1] += float(m["E_m"])
    finally:
        if own:
            await client.aclose()
    result = {"source": "pvgis", "fetched": int(time.time()), "key": plane_key(site, roofs), "monthly_kwh": [round(v, 1) for v in monthly]}
    await asyncio.to_thread(_meta_put, db, "expected_yield", result)
    return result


async def fetch_forecast(db: Database, site: dict[str, Any], roofs: list[dict[str, Any]], zone: ZoneInfo, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Hourly PV power forecast for today and the next two days from Open-Meteo's
    irradiance on each plane: W = irradiance (W/m²) × kWp × performance ratio."""
    hourly: dict[int, float] = {}
    if not planes(site, roofs):
        raise NoPlanes("keine Dachfläche mit kWp")
    own = client is None
    client = client or httpx.AsyncClient(timeout=30, headers={"User-Agent": USER_AGENT})
    try:
        for p in planes(site, roofs):
            r = await client.get(FORECAST_URL, params={
                "latitude": site["lat"], "longitude": site["lon"], "hourly": "global_tilted_irradiance",
                "tilt": p["tilt"], "azimuth": p["azimuth"], "timezone": "UTC", "forecast_days": 3,
            })
            r.raise_for_status()
            h = r.json()["hourly"]
            for t, gti in zip(h["time"], h["global_tilted_irradiance"]):
                if gti is None:
                    continue
                # the value is the mean of the preceding hour: the hour starts one hour earlier
                end = int(datetime.fromisoformat(t + "+00:00").timestamp())
                hourly[end - 3600] = hourly.get(end - 3600, 0.0) + float(gti) * p["kwp"] * PERFORMANCE_RATIO
    finally:
        if own:
            await client.aclose()
    days: dict[str, float] = {}
    for ts, w in hourly.items():
        d = datetime.fromtimestamp(ts, zone).date().isoformat()
        days[d] = days.get(d, 0.0) + w  # one hour at w watts = w Wh
    result = {
        "fetched": int(time.time()), "key": plane_key(site, roofs),
        "hourly": [[ts, round(w)] for ts, w in sorted(hourly.items())],
        "days_wh": {d: round(v) for d, v in sorted(days.items())},
    }
    await asyncio.to_thread(_meta_put, db, "forecast", result)
    return result


_geocode_cache: dict[str, list[dict[str, Any]]] = {}
_geocode_lock: asyncio.Lock | None = None
_geocode_last = [0.0]
_geocode_waiting = [0]


class GeocodeBusy(Exception):
    """Too many searches at once."""


async def geocode(query: str) -> list[dict[str, Any]]:
    """Places for a name or postcode (Open-Meteo geocoding, German names). Answers are
    cached and at most one request a second goes out, so Helio cannot be used to flood
    the service."""
    q = query.strip().lower()
    if q in _geocode_cache:
        return _geocode_cache[q]
    global _geocode_lock
    if _geocode_lock is None:
        _geocode_lock = asyncio.Lock()
    if _geocode_waiting[0] >= 3:
        raise GeocodeBusy()
    _geocode_waiting[0] += 1
    try:
        async with _geocode_lock:
            wait = 1.0 - (time.monotonic() - _geocode_last[0])
            if wait > 0:
                await asyncio.sleep(wait)
            _geocode_last[0] = time.monotonic()
            out = await _geocode(query)
    finally:
        _geocode_waiting[0] -= 1
    if len(_geocode_cache) > 200:
        _geocode_cache.clear()
    _geocode_cache[q] = out
    return out


async def _geocode(query: str) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=15, headers={"User-Agent": USER_AGENT}) as client:
        r = await client.get(GEOCODE_URL, params={"name": query, "count": 8, "language": "de", "format": "json"})
        r.raise_for_status()
        out = []
        for g in r.json().get("results") or []:
            parts = [g.get("name"), g.get("admin3") or g.get("admin2"), g.get("admin1"), g.get("country_code")]
            out.append({"name": ", ".join(p for p in parts if p), "lat": round(g["latitude"], 4), "lon": round(g["longitude"], 4)})
        return out


# --- measurements for the free charts -------------------------------------------------------
class ChannelRecorder:
    """Five-minute means of every numeric device value (voltages, currents, temperatures,
    frequency …) into channel_samples, written when the five-minute interval ends."""

    def __init__(self, db: Database, source: str = "live"):
        self.db = db
        self.source = source
        self.bucket: int | None = None
        self.acc: dict[tuple[str, str], list[float]] = {}

    @staticmethod
    def values(device_values: Iterable[tuple[str, dict[str, Any] | None]]) -> dict[tuple[str, str], float]:
        out = {}
        for dev, values in device_values:
            for k, v in (values or {}).items():
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or k.endswith(_SKIP_SUFFIX) or k in _SKIP_KEYS:
                    continue
                out[(dev, k)] = float(v)
        return out

    def add(self, now: float, device_values: Iterable[tuple[str, dict[str, Any] | None]]) -> None:
        start = int(now // BUCKET * BUCKET)
        if self.bucket is not None and start != self.bucket:
            self.flush()
        self.bucket = start
        for key, v in self.values(device_values).items():
            a = self.acc.setdefault(key, [0.0, 0])
            a[0] += v
            a[1] += 1

    def flush(self) -> None:
        """Writes the finished interval. If the caller's transaction is rolled back (leader
        lost), these five minutes are gone; acceptable for the free charts."""
        if self.bucket is None or not self.acc:
            self.acc = {}
            return
        rows = [(self.bucket, dev, ch, round(s / n, 3)) for (dev, ch), (s, n) in self.acc.items() if n]
        # one statement for all channels: the poll round's transaction stays short
        for i in range(0, len(rows), 200):
            chunk = rows[i:i + 200]
            self.db.execute(
                "INSERT INTO channel_samples (ts, device, channel, value, source) VALUES "
                + ",".join("(?,?,?,?,?)" for _ in chunk)
                + " ON CONFLICT(device, channel, ts) DO UPDATE SET value=excluded.value, source=excluded.source",
                [x for r in chunk for x in (*r, self.source)],
            )
        # read the list every time (once per five minutes): a rolled back transaction
        # then cannot leave a channel out of it
        known = {(d, c) for d, c in (_meta_get(self.db, "channels") or [])}
        new = {(dev, ch) for _, dev, ch, _v in rows} - known
        self.acc = {}
        if new:
            _meta_put(self.db, "channels", sorted(known | new))


# --- read side ----------------------------------------------------------------------------
class Analysis:
    def __init__(self, db: Database, zone: ZoneInfo, get_setting):
        self.db = db
        self.zone = zone
        self.get_setting = get_setting
        self.weather_enabled = True
        # adds the five-minute interval not yet written to the daily rows (Stats._with_extra),
        # so today's figures match the energy view to the watt-hour
        self.with_extra = lambda rows, first, last_excl: rows
        # consumption reads many five-minute rows: computed again only when a new row came in
        self._consumption_cache: dict[tuple, dict[str, Any]] = {}

    # expected yield ------------------------------------------------------------------------
    def expected(self) -> dict[str, Any]:
        site = self.get_setting("site") or {}
        roofs = self.get_setting("roofs") or []
        cached = _meta_get(self.db, "expected_yield")
        if cached and cached.get("key") == plane_key(site, roofs) and has_location(site):
            return cached
        kwp = sum(p["kwp"] for p in planes(site, roofs))
        return {
            "source": "typical", "fetched": None,
            "monthly_kwh": [round(kwp * DE_SPECIFIC_YIELD * s / 100, 1) for s in DE_MONTH_SHARE],
            "missing_location": not has_location(site),
            "error": (_meta_get(self.db, "weather_status") or {}).get("expected") if has_location(site) else None,
            "disabled": not self.weather_enabled,
        }

    # year comparison -----------------------------------------------------------------------
    def compare(self) -> dict[str, Any]:
        """Generation per month and year (all years with data), with the expected yield."""
        years: dict[str, list[float]] = {}
        days: dict[str, list[int]] = {}
        for r in self.with_extra(self.db.query("SELECT day, pv_wh FROM daily ORDER BY day"), "0000-01-01", "9999-12-31"):
            y, m = r["day"][:4], int(r["day"][5:7]) - 1
            years.setdefault(y, [0.0] * 12)[m] += r["pv_wh"] or 0.0
            days.setdefault(y, [0] * 12)[m] += 1
        for r in rest_rows(self.db):
            # days plus rest are the whole month (the running one: up to the import of its total)
            y, m = r["day"][:4], int(r["day"][5:7]) - 1
            years.setdefault(y, [0.0] * 12)[m] += r["pv_wh"]
            last = min(date.fromisoformat(local_day(r["until"], self.zone)), date.fromisoformat(month_days(r["day"][:7])[1]) - timedelta(days=1))
            counted = days.setdefault(y, [0] * 12)
            counted[m] = max(counted[m], last.day)
        return {
            "years": {y: [round(v, 1) for v in vals] for y, vals in years.items()},
            "days": days,
            "expected": self.expected(),
            # the same kWp the expectation is computed for (roof areas, else the plant)
            "kwp": round(sum(p["kwp"] for p in planes(self.get_setting("site") or {}, self.get_setting("roofs") or [])), 2) or None,
        }

    # battery ------------------------------------------------------------------------------
    def battery(self, first: str, last_excl: str, group: str) -> dict[str, Any]:
        site = self.get_setting("site") or {}
        cap_wh = float(site.get("battery_kwh") or 0) * 1000
        rows = self.with_extra(self.db.query(
            "SELECT day, bat_charge_wh, bat_discharge_wh, soc_min, soc_max FROM daily WHERE day >= ? AND day < ? ORDER BY day",
            (first, last_excl),
        ), first, last_excl)
        days = len(rows)
        rows = sorted(rest_rows(self.db, first, last_excl) + rows, key=lambda r: r["day"])
        buckets: dict[str, dict[str, Any]] = {}
        for r in rows:
            k = r["day"] if group == "day" else r["day"][:7] if group == "month" else r["day"][:4]
            b = buckets.setdefault(k, {"key": k, "charge_wh": 0.0, "discharge_wh": 0.0, "soc_min": None, "soc_max": None, "full_days": 0, "empty_days": 0, "days": 0})
            b["charge_wh"] += r["bat_charge_wh"] or 0.0
            b["discharge_wh"] += r["bat_discharge_wh"] or 0.0
            b["days"] += not r.get("rest")
            if r["soc_min"] is not None:
                b["soc_min"] = r["soc_min"] if b["soc_min"] is None else min(b["soc_min"], r["soc_min"])
                b["empty_days"] += r["soc_min"] <= 10
            if r["soc_max"] is not None:
                b["soc_max"] = r["soc_max"] if b["soc_max"] is None else max(b["soc_max"], r["soc_max"])
                b["full_days"] += r["soc_max"] >= 98
        out = list(buckets.values())
        for b in out:
            b["cycles"] = round(b["discharge_wh"] / cap_wh, 2) if cap_wh else None
        charge = sum(b["charge_wh"] for b in out)
        discharge = sum(b["discharge_wh"] for b in out)
        return {
            "buckets": out,
            "capacity_wh": cap_wh or None,
            "charge_wh": round(charge, 1),
            "discharge_wh": round(discharge, 1),
            "cycles": round(discharge / cap_wh, 1) if cap_wh else None,
            # over a few days the state of charge at the ends distorts the ratio
            "efficiency": round(discharge / charge, 3) if charge > 0 and days >= 7 else None,
            "full_days": sum(b["full_days"] for b in out),
            "empty_days": sum(b["empty_days"] for b in out),
            "days": days,
            "days_with_soc": sum(1 for r in rows if r["soc_min"] is not None),
        }

    # consumption ---------------------------------------------------------------------------
    def consumption(self, first: str, last_excl: str) -> dict[str, Any]:
        today = datetime.now(self.zone).date().isoformat()
        lo = max(first, "1970-01-02")
        # the running day is not over: it would pull averages and the profile down
        hi = min(last_excl, today)
        last_excl = min(last_excl, today)
        hi_date = date.fromisoformat(hi)
        # the profile reads five-minute rows: only the last year of the range, so "total"
        # over many years stays a quick query (calendar year, leap days included)
        year_before = (hi_date.replace(year=hi_date.year - 1) if not (hi_date.month == 2 and hi_date.day == 29) else hi_date - timedelta(days=366)).isoformat()
        lo = max(lo, year_before)
        start, end = day_bounds(lo, self.zone)[0], day_bounds(hi, self.zone)[0]
        latest = self.db.one("SELECT MAX(ts) AS ts FROM samples")
        # once an hour is enough for a typical day and the base load
        cache_key = (first, last_excl, start, end, (latest["ts"] or 0) // 3600 if latest else None)
        if cache_key in self._consumption_cache:
            return self._consumption_cache[cache_key]
        result = self._consumption(first, last_excl, start, end)
        if len(self._consumption_cache) > 16:
            self._consumption_cache.clear()
        self._consumption_cache[cache_key] = result
        return result

    def _consumption(self, first: str, last_excl: str, start: int, end: int) -> dict[str, Any]:
        load_sum = [0.0] * 24
        pv_sum = [0.0] * 24
        count = [0] * 24
        night: list[float] = []
        nights_by_day: dict[str, list[float]] = {}
        # hourly means in SQL (a year is 8,760 rows instead of 105,000); local hours in Python
        rows = self.db.query(
            "SELECT (ts / 3600) * 3600 AS h, AVG(load_w) AS load_w, AVG(COALESCE(pv_w, 0)) AS pv_w, "
            # without the car: night-time charging is not the house's base load
            "AVG(CASE WHEN load_w > COALESCE(ev_w, 0) THEN load_w - COALESCE(ev_w, 0) ELSE 0 END) AS house_w "
            "FROM samples WHERE ts >= ? AND ts < ? AND source <> 'estimate' AND load_w IS NOT NULL GROUP BY (ts / 3600) * 3600",
            (start, end),
        )
        for r in rows:
            local = datetime.fromtimestamp(int(r["h"]), self.zone)
            h = local.hour
            load_sum[h] += float(r["load_w"])
            pv_sum[h] += float(r["pv_w"] or 0.0)
            count[h] += 1
            if 1 <= h < 5:
                house = float(r["house_w"] or 0.0)
                night.append(house)
                nights_by_day.setdefault(local.date().isoformat(), []).append(house)
        weekday_sum = [0.0] * 7
        weekday_n = [0] * 7
        for r in self.db.query("SELECT day, load_wh FROM daily WHERE day >= ? AND day < ? AND source <> 'import_month'", (first, last_excl)):
            wd = date.fromisoformat(r["day"]).weekday()
            weekday_sum[wd] += r["load_wh"] or 0.0
            weekday_n[wd] += 1
        base = statistics.median(night) if night else None
        return {
            "profile": [
                {"hour": h, "load_w": round(load_sum[h] / count[h]) if count[h] else None, "pv_w": round(pv_sum[h] / count[h]) if count[h] else None}
                for h in range(24)
            ],
            "profile_days": len({d for d in nights_by_day}) or None,
            "base_load_w": round(base) if base is not None else None,
            # per night, so a trend or a single odd night shows
            "base_by_day": [[d, round(statistics.median(v))] for d, v in sorted(nights_by_day.items())],
            "base_wh_per_year": round(base * 8760) if base is not None else None,
            "weekday_wh": [round(weekday_sum[i] / weekday_n[i]) if weekday_n[i] else None for i in range(7)],
            "weekday_days": weekday_n,
        }

    # forecast ------------------------------------------------------------------------------
    def forecast(self) -> dict[str, Any]:
        site = self.get_setting("site") or {}
        roofs = self.get_setting("roofs") or []
        if not self.weather_enabled:
            return {"available": False, "reason": "disabled"}
        if not has_location(site):
            return {"available": False, "reason": "location"}
        f = _meta_get(self.db, "forecast")
        if not f or f.get("key") != plane_key(site, roofs) or time.time() - f.get("fetched", 0) > 12 * 3600:
            return {"available": False, "reason": "pending", "error": (_meta_get(self.db, "weather_status") or {}).get("forecast")}
        today = datetime.now(self.zone).date()
        tomorrow = (today + timedelta(days=1)).isoformat()
        start, end = day_bounds(today.isoformat(), self.zone)[0], day_bounds((today + timedelta(days=2)).isoformat(), self.zone)[0]
        return {
            "available": True,
            "fetched": f["fetched"],
            "today_wh": f["days_wh"].get(today.isoformat()),
            "tomorrow_wh": f["days_wh"].get(tomorrow),
            "hourly": [h for h in f["hourly"] if start <= h[0] < end],
        }

    # free charts --------------------------------------------------------------------------
    def channels(self) -> list[dict[str, str]]:
        return [{"device": d, "channel": c} for d, c in (_meta_get(self.db, "channels") or [])]

    def channel_series(self, device: str, channels: list[str], start: int, end: int) -> dict[str, list[list[float]]]:
        if not channels:
            return {}
        marks = ",".join("?" for _ in channels)
        out: dict[str, list[list[float]]] = {c: [] for c in channels}
        for r in self.db.query(
            f"SELECT ts, channel, value FROM channel_samples WHERE device = ? AND channel IN ({marks}) AND ts >= ? AND ts < ? ORDER BY ts",
            (device, *channels, start, end),
        ):
            out[r["channel"]].append([r["ts"], r["value"]])
        return out
