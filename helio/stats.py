"""Read side: history for the charts, totals, ratios and the euro evaluation."""

from __future__ import annotations

import bisect
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .db import ENERGY_FIELDS, Database

from .gaps import incomplete_estimate
from .months import rest_rows
from .prices import household_ct
from .timeutil import BUCKET, day_bounds

WEEKDAYS_SHORT = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
MONTHS = ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"]


def kpis(t: dict[str, float]) -> dict[str, float | None]:
    pv, load = t.get("pv_wh", 0.0), t.get("load_wh", 0.0)
    imp, exp = t.get("import_wh", 0.0), t.get("export_wh", 0.0)
    self_used = max(0.0, pv - exp)
    return {
        "self_consumption_wh": self_used,
        "self_consumption_rate": (self_used / pv) if pv > 0 else None,
        "autarky_rate": (1 - imp / load) if load > 0 else None,
        "direct_use_wh": max(0.0, self_used - t.get("bat_charge_wh", 0.0)),
    }


def _sum(rows: list[dict[str, Any]]) -> dict[str, float]:
    return {f: round(sum((r.get(f) or 0.0) for r in rows), 1) for f in ENERGY_FIELDS}


class Stats:
    def __init__(self, db: Database, zone: ZoneInfo, get_tariff):
        self.db = db
        self.zone = zone
        self.get_tariff = get_tariff
        self._orientation: tuple[tuple[int, int], dict] | None = None
        # returns (day, energies) of the interval not written yet, or None (set by the engine)
        self.live_extra = None

    def _extra(self) -> tuple[str, dict[str, float]] | None:
        try:
            return self.live_extra() if self.live_extra else None
        except Exception:
            return None

    def _with_extra(self, rows: list[dict[str, Any]], first: str, last_excl: str) -> list[dict[str, Any]]:
        """Daily rows with the unwritten interval added to its day, so today, this month and
        this year show the same energy as the live view."""
        extra = self._extra()
        if not extra or not (first <= extra[0] < last_excl):
            return rows
        day, e = extra
        out, found = [], False
        for r in rows:
            if r["day"] == day:
                r = {**r, **{f: (r.get(f) or 0.0) + v for f, v in e.items()}}
                found = True
            out.append(r)
        if not found:
            out.append({"day": day, "pv_peak_w": None, "soc_min": None, "soc_max": None, "source": "live", **e})
            out.sort(key=lambda r: r["day"])
        return out

    def counting_since(self, day: str) -> int | None:
        """Start of the first five-minute row of a day that Helio did not record from
        midnight on (first start, outage); None when the day is complete or imported."""
        start, end = day_bounds(day, self.zone)
        row = self.db.one("SELECT MIN(ts) AS t FROM samples WHERE ts >= ? AND ts < ?", (start, end))
        daily = self.db.one("SELECT source FROM daily WHERE day=?", (day,))
        if daily and daily["source"] in ("import", "import_month"):
            return None
        first = row["t"] if row and row["t"] is not None else None
        if first is None:
            extra = self._extra()
            return int(time.time()) if extra and extra[0] == day else None
        return first if first - start >= 15 * 60 else None

    def gaps(self, day: str) -> list[list[int]]:
        """Stretches of a day without five-minute rows (15 minutes or more), as
        [start, end] in epoch seconds; today's open end counts up to now."""
        start, end = day_bounds(day, self.zone)
        daily = self.db.one("SELECT source FROM daily WHERE day=?", (day,))
        if daily and daily["source"] in ("import", "import_month"):
            return []  # the day's totals come from an import, nothing is missing
        rows = self.db.query("SELECT ts FROM samples WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end))
        out: list[list[int]] = []
        prev = None
        for r in rows:
            if prev is not None and r["ts"] - (prev + 300) >= 900:
                out.append([prev + 300, r["ts"]])
            prev = r["ts"]
        now = int(time.time())
        if prev is not None and start <= now < end and now - (prev + 300) >= 900:
            out.append([prev + 300, now])
        elif prev is not None and now >= end and end - (prev + 300) >= 900:
            # a past day whose recording stopped before midnight
            out.append([prev + 300, end])
        return out

    # --- euro ---------------------------------------------------------------------------
    def _prices(self, start: int, end: int) -> tuple[list[int], list[float]]:
        rows = self.db.query("SELECT ts, eur_mwh FROM prices WHERE ts >= ? AND ts < ? ORDER BY ts", (start - 3600, end))
        return [r["ts"] for r in rows], [r["eur_mwh"] for r in rows]

    def finance(self, start: int, end: int, daily_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Euro figures for [start, end). Five-minute rows use the price of their interval;
        what is known only as an imported daily value uses the fixed price."""
        tariff = self.get_tariff()
        feed = float(tariff["feedin_ct"]) / 100
        stamps, prices = self._prices(start, end)
        samples = self.db.query(
            "SELECT ts, pv_wh, import_wh, export_wh, ev_wh, ev_pv_wh, ev_bat_wh FROM samples WHERE ts >= ? AND ts < ?",
            (start, end),
        )
        cost = revenue = savings = ev_cost = 0.0
        price_weight = imp_total = 0.0
        # what the five-minute rows of a day hold, to price only the rest of its daily value
        covered: dict[str, dict[str, float]] = {}
        for s in samples:
            i = bisect.bisect_right(stamps, s["ts"]) - 1
            eur_mwh = prices[i] if i >= 0 and s["ts"] - stamps[i] < 3600 else None
            ct = household_ct(eur_mwh, tariff) / 100
            imp = (s["import_wh"] or 0) / 1000
            cost += imp * ct
            revenue += (s["export_wh"] or 0) / 1000 * feed
            self_used = max(0.0, (s["pv_wh"] or 0) - (s["export_wh"] or 0)) / 1000
            savings += self_used * ct
            ev_grid = max(0.0, (s["ev_wh"] or 0) - (s["ev_pv_wh"] or 0) - (s["ev_bat_wh"] or 0)) / 1000
            ev_cost += ev_grid * ct + ((s["ev_pv_wh"] or 0) + (s["ev_bat_wh"] or 0)) / 1000 * feed
            price_weight += imp * ct
            imp_total += imp
            day = covered.setdefault(datetime.fromtimestamp(s["ts"], self.zone).date().isoformat(), {})
            for f in ("pv_wh", "import_wh", "export_wh", "ev_wh", "ev_pv_wh", "ev_bat_wh"):
                day[f] = day.get(f, 0.0) + (s[f] or 0)
        fixed = float(tariff["import_ct"]) / 100
        for d in daily_rows or []:
            if d["day"] in covered and not d.get("rest"):
                if d.get("source") != "import":
                    continue
                # an imported daily value holds the whole day, the rows only a part of it
                d = {f: max(0.0, (d.get(f) or 0) - v) for f, v in covered[d["day"]].items()}
            imp = (d.get("import_wh") or 0) / 1000
            cost += imp * fixed
            revenue += (d.get("export_wh") or 0) / 1000 * feed
            savings += max(0.0, (d.get("pv_wh") or 0) - (d.get("export_wh") or 0)) / 1000 * fixed
            ev_grid = max(0.0, (d.get("ev_wh") or 0) - (d.get("ev_pv_wh") or 0) - (d.get("ev_bat_wh") or 0)) / 1000
            ev_cost += ev_grid * fixed + ((d.get("ev_pv_wh") or 0) + (d.get("ev_bat_wh") or 0)) / 1000 * feed
        # the base price only for the time with data: from the first recorded day to today
        first = self.bounds()["first"]
        base_from = day_bounds(first, self.zone)[0] if first else end
        base_to = day_bounds(today(self.zone), self.zone)[1]
        base = float(tariff.get("monthly_base_eur") or 0) * max(0, min(end, base_to) - max(start, base_from)) / 86400 / 30.4375
        return {
            "import_cost_eur": round(cost, 2),
            "base_cost_eur": round(base, 2),
            "prices_available": bool(prices),
            "feedin_revenue_eur": round(revenue, 2),
            "savings_eur": round(savings, 2),
            "benefit_eur": round(savings + revenue, 2),
            "ev_cost_eur": round(ev_cost, 2),
            "avg_import_ct": round(price_weight / imp_total * 100, 2) if imp_total else None,
            "feedin_ct": float(tariff["feedin_ct"]),
            "price_mode": tariff["import_mode"],
            "estimated": not tariff.get("user_set", False),
        }

    # --- history ------------------------------------------------------------------------
    def day(self, day: str) -> dict[str, Any]:
        start, end = day_bounds(day, self.zone)
        points = self.db.query(
            "SELECT ts, pv_w, load_w, import_w, export_w, bat_charge_w, bat_discharge_w, ev_w, soc, source FROM samples "
            "WHERE ts >= ? AND ts < ? ORDER BY ts",
            (start, end),
        )
        inv: dict[str, list] = {}
        for r in self.db.query(
            "SELECT ts, device, power_w, energy_wh FROM inverter_samples WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end)
        ):
            inv.setdefault(r["device"], []).append([r["ts"], r["power_w"], r["energy_wh"]])
        inputs: dict[str, list] = {}
        for r in self.db.query(
            "SELECT ts, input, power_w, energy_wh FROM input_samples WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end)
        ):
            inputs.setdefault(r["input"], []).append([r["ts"], r["power_w"], r["energy_wh"]])
        daily = self.db.one("SELECT * FROM daily WHERE day=?", (day,))
        if daily is None:  # the 1st of a month whose rest is known only as a monthly value
            daily = next((r for r in rest_rows(self.db) if r["day"] == day), None)
        merged = self._with_extra([daily] if daily else [], day, day + "~")
        totals = {f: round((merged[0] if merged else {}).get(f) or 0.0, 1) for f in ENERGY_FIELDS}
        stamps, prices = self._prices(start, end)
        return {
            "period": "day",
            "key": day,
            "points": points,
            "inverters": inv,
            "inverter_totals": self._inverter_totals("day = ?", (day,)),
            "inputs": inputs,
            "input_totals": self._input_totals("day = ?", (day,)),
            "totals": totals,
            "peak_w": (daily or {}).get("pv_peak_w"),
            "soc_min": (daily or {}).get("soc_min"),
            "soc_max": (daily or {}).get("soc_max"),
            "kpi": kpis(totals),
            "finance": self.finance(start, end, [daily] if daily else []),
            "prices": [[t, p] for t, p in zip(stamps, prices) if start <= t < end],
            "source": (daily or {}).get("source"),
            "counting_since": self.counting_since(day),
            "estimate_incomplete": any(p["source"] == "estimate" for p in points) and incomplete_estimate(self.db, start, end),
            "gaps": self.gaps(day),
        }

    def _inverter_totals(self, where: str, params: tuple) -> dict[str, float]:
        return {
            r["device"]: r["e"]
            for r in self.db.query(f"SELECT device, SUM(energy_wh) AS e FROM inverter_daily WHERE {where} GROUP BY device", params)
        }

    def _input_totals(self, where: str, params: tuple) -> dict[str, float]:
        return {
            r["input"]: r["e"]
            for r in self.db.query(f"SELECT input, SUM(energy_wh) AS e FROM input_daily WHERE {where} GROUP BY input", params)
        }

    def input_orientation(self, days: int = 14) -> dict[str, dict[str, Any]]:
        """Guess the orientation of each PV input from when in the day it produces: the
        energy-weighted mean time of day against the plant's own (taken as south). Morning
        inputs face east, afternoon inputs west. The result changes slowly, so it is kept
        for an hour."""
        now = int(time.time())
        key = (days, now // 3600)
        if self._orientation and self._orientation[0] == key:
            return self._orientation[1]
        out = self._orientation_uncached(now - days * 86400)
        self._orientation = (key, out)
        return out

    def _orientation_uncached(self, since: int) -> dict[str, dict[str, Any]]:
        rows = self.db.query(
            "SELECT input, ts, energy_wh FROM input_samples WHERE ts >= ? AND energy_wh > 0", (since,)
        )
        acc: dict[str, list[float]] = {}
        total = [0.0, 0.0]
        for r in rows:
            local = datetime.fromtimestamp(r["ts"] + BUCKET // 2, self.zone)
            hour = local.hour + local.minute / 60
            e = r["energy_wh"]
            a = acc.setdefault(r["input"], [0.0, 0.0])
            a[0] += hour * e
            a[1] += e
            total[0] += hour * e
            total[1] += e
        if not total[1]:
            return {}
        noon = total[0] / total[1]
        out = {}
        for key, (he, e) in acc.items():
            if e < 50:  # too little energy to tell
                continue
            shift = he / e - noon
            if shift <= -1.0:
                guess = "Ost"
            elif shift <= -0.4:
                guess = "Südost"
            elif shift < 0.4:
                guess = "Süd"
            elif shift < 1.0:
                guess = "Südwest"
            else:
                guess = "West"
            out[key] = {"orientation": guess, "shift_h": round(shift, 2), "energy_wh": round(e, 1)}
        return out

    def _range(self, first: str, last_excl: str, group: str, label) -> dict[str, Any]:
        stored = self.db.query("SELECT * FROM daily WHERE day >= ? AND day < ? ORDER BY day", (first, last_excl))
        rests = rest_rows(self.db, first, last_excl)
        rows = sorted(rests + self._with_extra(stored, first, last_excl), key=lambda r: r["day"])
        stored = rests + stored
        groups: dict[str, list] = {}
        for r in rows:
            groups.setdefault(group_key(r["day"], group), []).append(r)
        buckets = []
        for key, rs in groups.items():
            t = _sum(rs)
            b_start, b_end = self._bucket_bounds(key, group)
            buckets.append({
                "key": key, "label": label(key), **t, "pv_peak_w": max((r["pv_peak_w"] or 0) for r in rs), "days": sum(1 for r in rs if not r.get("rest")), **kpis(t),
                "finance": self.finance(b_start, b_end, [r for r in stored if group_key(r["day"], group) == key]),
            })
        inv: dict[str, dict[str, float]] = {}
        for r in self.db.query("SELECT day, device, energy_wh FROM inverter_daily WHERE day >= ? AND day < ?", (first, last_excl)):
            k = group_key(r["day"], group)
            inv.setdefault(r["device"], {})
            inv[r["device"]][k] = inv[r["device"]].get(k, 0.0) + (r["energy_wh"] or 0)
        inputs: dict[str, dict[str, float]] = {}
        for r in self.db.query("SELECT day, input, energy_wh FROM input_daily WHERE day >= ? AND day < ?", (first, last_excl)):
            k = group_key(r["day"], group)
            inputs.setdefault(r["input"], {})
            inputs[r["input"]][k] = inputs[r["input"]].get(k, 0.0) + (r["energy_wh"] or 0)
        totals = _sum(rows)
        lo = max(first, "1970-01-02")
        hi = min(last_excl, "2200-01-01")
        start = day_bounds(lo, self.zone)[0]
        end = day_bounds(hi, self.zone)[0]
        return {
            "buckets": buckets,
            "inverters": inv,
            "inverter_totals": self._inverter_totals("day >= ? AND day < ?", (first, last_excl)),
            "inputs": inputs,
            "input_totals": self._input_totals("day >= ? AND day < ?", (first, last_excl)),
            "totals": totals,
            "kpi": kpis(totals),
            "finance": self.finance(start, end, stored),
            "peak_w": max((r["pv_peak_w"] or 0) for r in rows) if rows else None,
        }

    def _bucket_bounds(self, key: str, group: str) -> tuple[int, int]:
        if group == "day":
            return day_bounds(key, self.zone)
        if group == "month":
            y, m = map(int, key.split("-"))
            return day_bounds(f"{y}-{m:02d}-01", self.zone)[0], day_bounds(f"{y + (m == 12)}-{(m % 12) + 1:02d}-01", self.zone)[0]
        y = int(key)
        return day_bounds(f"{y}-01-01", self.zone)[0], day_bounds(f"{y + 1}-01-01", self.zone)[0]

    def week(self, monday: str) -> dict[str, Any]:
        nxt = (date.fromisoformat(monday) + timedelta(days=7)).isoformat()
        return {"period": "week", "key": monday, **self._range(monday, nxt, "day", lambda k: WEEKDAYS_SHORT[date.fromisoformat(k).weekday()])}

    def month(self, month: str) -> dict[str, Any]:
        y, m = map(int, month.split("-"))
        nxt = f"{y + (m == 12)}-{(m % 12) + 1:02d}-01"
        return {"period": "month", "key": month, **self._range(f"{y}-{m:02d}-01", nxt, "day", lambda k: str(int(k[8:10])))}

    def year(self, year: int) -> dict[str, Any]:
        return {"period": "year", "key": str(year), **self._range(f"{year}-01-01", f"{year + 1}-01-01", "month", lambda k: MONTHS[int(k[5:7]) - 1])}

    def total(self) -> dict[str, Any]:
        return {"period": "total", "key": "total", **self._range("0000-01-01", "9999-12-31", "year", lambda k: k)}

    def bounds(self) -> dict[str, Any]:
        r = self.db.one("SELECT MIN(day) AS first, MAX(day) AS last FROM daily")
        first = min([r["day"] for r in rest_rows(self.db)] + ([r["first"]] if r and r["first"] else []), default=None)
        return {"first": first, "last": r["last"] if r else None}


def group_key(day: str, group: str) -> str:
    if group == "day":
        return day
    if group == "month":
        return day[:7]
    return day[:4]


def today(zone: ZoneInfo) -> str:
    return datetime.now(zone).date().isoformat()


def parse_day(value: str | None, zone: ZoneInfo) -> str:
    if not value:
        return today(zone)
    return date.fromisoformat(value).isoformat()
