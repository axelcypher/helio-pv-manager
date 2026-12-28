"""Filling recording gaps from the device counters.

When Helio loses the devices (VPN down, restart, crash), the five-minute rows of that time
are missing, while the devices keep counting: total yield per inverter (AC), grid import and
export (relayed from the Sunny Home Manager) and the battery's state of charge. After the
gap the difference of those counters says exactly how much energy flowed; only the course
inside the gap is unknown. This module books that energy into the missing five-minute rows
with source "estimate":

- import and export are the grid counter differences; consumption is AC of all inverters
  plus import minus export (exact whatever the battery did); PV per inverter is its yield,
  for the hybrid its AC yield minus the battery's net output (state of charge x capacity),
- the course follows the average day profile of the last 14 days (PV and consumption);
  export goes where PV exceeds consumption, import where it falls short, and the battery
  closes each interval's balance (its net over the gap equals the measured change),
- rows that already exist inside the gap (an import) stay and are subtracted; days that
  exist only as an imported daily value are left out.

Every gap is kept in the table `gaps` (start and end counters), so an import that covers
only part of it can rebalance the rest (`refill_after_import`). An import from the Sunny
Portal replaces estimated rows, so the estimate only stands until real values arrive.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .db import Database
from .timeutil import BUCKET, day_bounds, local_day

log = logging.getLogger("helio.gaps")

ESTIMATE = "estimate"
MAX_GAP = 7 * 86400  # longer outages are left to an import: a flat week says nothing
SETTLE = 600  # seconds after the reconnect to wait for counters of devices still offline
STALE = 900  # a counter last read longer than this before the gap does not mark its start
HISTORY_DAYS = 14
# plausibility per counter: the most power the plant can deliver or draw (W)
MAX_W = {"grid_import_total_wh": 60000, "grid_export_total_wh": 30000, "bat_charge_total_wh": 10000, "bat_discharge_total_wh": 10000}
MAX_INVERTER_W = 12000
MAX_BATTERY_W = 10000
COUNTER_PREFIXES = ("grid_", "inv_", "bat_")

GAPS_TABLE = """
CREATE TABLE IF NOT EXISTS gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    ts_from INTEGER NOT NULL,
    ts_to INTEGER NOT NULL,
    start TEXT NOT NULL,
    "end" TEXT NOT NULL,
    filled INTEGER NOT NULL DEFAULT 0,
    complete INTEGER NOT NULL DEFAULT 1
)
"""


def ensure_table(db: Database) -> None:
    """The table comes with the schema (db.py); a table from an early build gets the
    complete column."""
    if db.is_postgres:
        return  # created with the schema, complete column included
    db.execute(GAPS_TABLE)
    if "complete" not in db.columns("gaps"):
        db.execute("ALTER TABLE gaps ADD COLUMN complete INTEGER NOT NULL DEFAULT 1")


def incomplete_estimate(db: Database, start: int, end: int) -> bool:
    """True if an estimate between start and end lacks some inverter (its generation and
    consumption are too low)."""
    return bool(db.one("SELECT 1 AS x FROM gaps WHERE filled=1 AND complete=0 AND ts_to > ? AND ts_from < ?", (start, end)))


# --- persisted points -------------------------------------------------------------------
def _meta_get(db: Database, key: str) -> Any:
    row = db.one("SELECT value FROM meta WHERE key=?", (key,))
    if not row:
        return None
    try:
        return json.loads(row["value"])
    except ValueError:
        return None


def _meta_set(db: Database, key: str, value: Any) -> None:
    if value is None:
        db.execute("DELETE FROM meta WHERE key=?", (key,))
        return
    db.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)),
    )


def _valid_point(p: Any) -> bool:
    return isinstance(p, dict) and isinstance(p.get("ts"), (int, float)) and isinstance(p.get("counters"), dict)


# --- totals -----------------------------------------------------------------------------
def _delta(start: float | None, end: float | None, max_w: float, seconds: float) -> float | None:
    if start is None or end is None:
        return None
    d = end - start
    if d < 0 or d > max_w * seconds / 3600 * 1.2:
        return None  # counter reset, device swapped or a misread
    return float(d)


def gap_totals(
    start: dict[str, Any], end: dict[str, Any], seconds: float, battery_wh: float | None, hybrid_cap: float | None = None
) -> dict[str, Any] | None:
    """Energy that flowed between two counter readings; None if the grid counters (needed
    for the consumption) are missing or implausible. hybrid_cap: the most PV a hybrid can
    have produced (0 at night); what its DC side holds beyond that came from the grid into
    its battery."""
    c0, c1 = dict(start.get("counters") or {}), dict(end.get("counters") or {})
    # a counter read after the reconnect (device answered late) also holds energy from after
    # the gap: scale its difference back to the gap's length
    read = end.get("read") or {}
    for key, at in read.items():
        if key in c0 and key in c1 and float(at) > float(end["ts"]):
            c1[key] = c0[key] + (c1[key] - c0[key]) * seconds / (float(at) - float(start["ts"]))
    imp = _delta(c0.get("grid_import_total_wh"), c1.get("grid_import_total_wh"), MAX_W["grid_import_total_wh"], seconds)
    exp = _delta(c0.get("grid_export_total_wh"), c1.get("grid_export_total_wh"), MAX_W["grid_export_total_wh"], seconds)
    if imp is None or exp is None:
        return None
    # battery net output: its own counters if the device has them, else the change of the
    # state of charge times the capacity
    charge = _delta(c0.get("bat_charge_total_wh"), c1.get("bat_charge_total_wh"), MAX_W["bat_charge_total_wh"], seconds)
    discharge = _delta(c0.get("bat_discharge_total_wh"), c1.get("bat_discharge_total_wh"), MAX_W["bat_discharge_total_wh"], seconds)
    net: float | None = None
    if charge is not None and discharge is not None:
        net = discharge - charge
    else:
        soc0, soc1 = start.get("soc"), end.get("soc")
        if soc0 is not None and soc1 is not None and battery_wh:
            net = (float(soc0) - float(soc1)) / 100 * battery_wh
    # every inverter seen at either end must have a plausible difference, else the
    # consumption (from AC) and the generation are incomplete
    keys = {k for k in set(c0) | set(c1) if k.startswith(("inv_total:", "inv_ac_total:"))}
    pv: dict[str, float] = {}
    hybrids: set[str] = set()
    pv_known = True
    ac_total = 0.0
    ac_in = 0.0  # drawn by a hybrid from the house to charge its battery
    complete = True
    for key in sorted(keys):
        d = _delta(c0.get(key), c1.get(key), MAX_INVERTER_W, seconds)
        dev = key.split(":", 1)[1]
        if d is None:
            complete = False
            continue
        ac_total += d
        # a plain inverter's yield is its PV; a hybrid's AC yield includes the battery
        if key.startswith("inv_ac_total:"):
            hybrids.add(dev)
            if net is None:
                # without the battery's change its share of the AC yield is unknown
                pv[dev] = 0.0
                pv_known = False
            else:
                # DC balance: PV + AC drawn = AC yield - battery net output
                dc = max(0.0, d - net)
                pv[dev] = dc if hybrid_cap is None else min(dc, hybrid_cap)
                ac_in += dc - pv[dev]
        else:
            pv[dev] = d
    if complete and keys:
        # without a hybrid the battery has its own inverter, which is not in the AC yields
        load = max(0.0, ac_total - ac_in + imp - exp + (0.0 if hybrids else net or 0.0))
    else:
        load = max(0.0, sum(pv.values()) + imp + (net or 0.0) - exp)
    complete = complete and pv_known
    return {
        "pv_wh": sum(pv.values()),
        "load_wh": load,
        "import_wh": imp,
        "export_wh": exp,
        "battery_net_wh": net,
        "inverters": pv,
        "hybrids": sorted(hybrids),
        "complete": complete and bool(keys),
        "battery_unknown": not pv_known,
    }


# --- course -----------------------------------------------------------------------------
def day_profile(db: Database, zone: ZoneInfo, before: int) -> dict[int, tuple[float, float]]:
    """Average PV and consumption per five-minute slot of the day (local time) over the last
    days before a gap, from rows that were measured or imported."""
    rows = db.query(
        "SELECT ts, pv_wh, load_wh FROM samples WHERE ts >= ? AND ts < ? AND source NOT IN (?, 'sim')",
        (before - HISTORY_DAYS * 86400, before, ESTIMATE),
    )
    sums: dict[int, list[float]] = {}
    for r in rows:
        acc = sums.setdefault(_slot(r["ts"], zone), [0.0, 0.0, 0])
        acc[0] += r["pv_wh"] or 0.0
        acc[1] += r["load_wh"] or 0.0
        acc[2] += 1
    return {slot: (a[0] / a[2], a[1] / a[2]) for slot, a in sums.items()}


def _slot(ts: float, zone: ZoneInfo) -> int:
    t = datetime.fromtimestamp(ts, zone)
    return (t.hour * 60 + t.minute) // 5


def _spread(total: float, weights: list[float], fallback: list[float] | None = None) -> list[float]:
    if total <= 0 or not weights:
        return [0.0] * len(weights)
    s = sum(weights)
    if s <= 0:
        if fallback is not None and sum(fallback) > 0:
            return _spread(total, fallback)
        return [total / len(weights)] * len(weights)
    return [total * w / s for w in weights]


def _hybrid_ratio(db: Database, hybrids: list[str], before: int) -> float | None:
    """Hybrid PV per Wh of the plain inverters over the last days (measured or imported)."""
    rows = db.query(
        "SELECT device, SUM(energy_wh) AS e FROM inverter_samples WHERE ts >= ? AND ts < ? AND source NOT IN (?, 'sim') GROUP BY device",
        (before - HISTORY_DAYS * 86400, before, ESTIMATE),
    )
    hyb = sum(r["e"] or 0.0 for r in rows if r["device"] in hybrids)
    plain = sum(r["e"] or 0.0 for r in rows if r["device"] not in hybrids)
    return hyb / plain if plain > 1000 and hyb > 0 else None


def _imported_days(db: Database, zone: ZoneInfo, first: int, last: int) -> dict[str, dict[str, Any]]:
    """Days touching [first, last) that exist only as an imported daily value (monthly
    totals, stored under the 1st, are not days)."""
    out: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    ts = first
    while ts < last:
        day = local_day(ts, zone)
        if day not in seen:
            seen.add(day)
            row = db.one("SELECT * FROM daily WHERE day=? AND source='import'", (day,))
            if row:
                out[day] = row
        ts += 3600
    day = local_day(last - 1, zone)
    if day not in seen:
        row = db.one("SELECT * FROM daily WHERE day=? AND source='import'", (day,))
        if row:
            out[day] = row
    return out


def fill_gap(
    db: Database, zone: ZoneInfo, start: dict[str, Any], end: dict[str, Any], battery_wh: float | None, replace: bool = False,
    record: str | None = None,
) -> dict[str, Any] | None:
    """Book the energy between two counter readings into the missing five-minute rows.
    Returns a summary for the event (rows > 0 when filled, else with a reason), or None when
    no whole interval is missing. replace: earlier estimates in the gap are booked anew (in
    the same transaction). record: source under which the gap is kept in `gaps` (in the
    same transaction as its rows)."""
    t0, t1 = float(start["ts"]), float(end["ts"])
    seconds = t1 - t0
    first = int(t0 // BUCKET * BUCKET) + BUCKET
    last = int(t1 // BUCKET * BUCKET)  # exclusive: the bucket of t1 is recorded live
    if last <= first:
        return None
    base = {"from": first, "to": last, "rows": 0}
    if seconds > MAX_GAP:
        return base | {"reason": "die Lücke länger als sieben Tage war"}
    totals = gap_totals(start, end, seconds, battery_wh)
    if totals is None:
        return base | {"reason": "der Stromzähler keine brauchbaren Werte lieferte"}
    profile = day_profile(db, zone, int(t0))
    gap_known = [profile.get(_slot(ts, zone)) for ts in range(first, last, BUCKET)]
    if totals["hybrids"]:
        # how much PV the hybrid can have produced: none at night (history saw no sun at these
        # times), else its usual share next to the plain inverters' counted yield
        if all(k is not None and k[0] <= 0 for k in gap_known):
            cap: float | None = 0.0
        else:
            plain = sum(e for dev, e in totals["inverters"].items() if dev not in totals["hybrids"])
            ratio = _hybrid_ratio(db, totals["hybrids"], int(t0))
            cap = plain * ratio * 1.25 / len(totals["hybrids"]) if ratio is not None and plain > 0 else None
        totals = gap_totals(start, end, seconds, battery_wh, cap) or totals
    remaining = {f: totals[f] for f in ("pv_wh", "load_wh", "import_wh", "export_wh")}
    net = totals["battery_net_wh"]
    # rows already there (an import) are part of the counter difference
    existing = db.query("SELECT * FROM samples WHERE ts >= ? AND ts < ?", (first, last))
    if replace:
        existing = [r for r in existing if r["source"] != ESTIMATE]
    # every row there keeps its slot; simulator leftovers are not part of the counters
    taken = {r["ts"] for r in existing}
    existing = [r for r in existing if r["source"] != "sim"]

    def subtract(row: dict[str, Any]) -> None:
        nonlocal net
        for f in remaining:
            remaining[f] -= row.get(f) or 0.0
        if net is not None:
            net -= (row.get("bat_discharge_wh") or 0.0) - (row.get("bat_charge_wh") or 0.0)

    for r in existing:
        subtract(r)
    # days that exist only as an imported daily value: their slots stay empty (an estimate
    # never replaces an imported value); whole days inside the gap are subtracted
    for day, row in _imported_days(db, zone, first, last).items():
        d0, d1 = day_bounds(day, zone)
        if not (d0 >= t0 and d1 <= t1):
            # its share of the counter difference is unknown: it would land on the other days
            return base | {"reason": f"für den {day[8:10]}.{day[5:7]}. schon ein importierter Tageswert vorliegt"}
        taken.update(range(max(first, d0), min(last, d1), BUCKET))
        subtract(row)
    remaining = {f: max(0.0, v) for f, v in remaining.items()}
    slots = [ts for ts in range(first, last, BUCKET) if ts not in taken]
    if not slots:
        return None
    known = [profile.get(_slot(ts, zone)) for ts in slots]
    # slots without history: a plain daylight shape (6 to 20 o'clock)
    daylight = [1.0 if 6 <= datetime.fromtimestamp(ts, zone).hour < 20 else 0.0 for ts in slots]
    pv_w = [k[0] if k else d for k, d in zip(known, daylight)]
    inverters = dict(totals["inverters"])
    avg_load = (sum(v[1] for v in profile.values()) / len(profile)) if profile else 1.0
    load_w = [k[1] if k else avg_load for k in known]
    if net is not None:
        # the battery's net closes the balance of what is booked: with PV fixed (a hybrid
        # floored at zero, a night) and rows subtracted, the state of charge (whole percent,
        # losses) would no longer add up. The state of charge still shapes the curve.
        net = remaining["load_wh"] + remaining["export_wh"] - remaining["import_wh"] - remaining["pv_wh"]
    pv = _spread(remaining["pv_wh"], pv_w, daylight)
    load = _spread(remaining["load_wh"], load_w)
    surplus = [max(0.0, p - q) for p, q in zip(pv, load)]
    deficit = [max(0.0, q - p) for p, q in zip(pv, load)]
    export = _spread(remaining["export_wh"], surplus, pv)
    imp = _spread(remaining["import_wh"], deficit, load)
    charge, discharge = _battery(pv, load, export, imp, net)
    pv_sum = sum(inverters.values())
    shares = {dev: (e / pv_sum if pv_sum else 0.0) for dev, e in inverters.items()}
    socs = _soc_curve(start.get("soc"), end.get("soc"), charge, discharge, battery_wh, slots, t0, seconds)
    hours = BUCKET / 3600
    days: set[str] = set()
    with db.tx() as conn:
        if replace:
            for table in ("samples", "inverter_samples", "input_samples"):
                conn.execute(f"DELETE FROM {table} WHERE ts >= ? AND ts < ? AND source=?", (first, last, ESTIMATE))
        for i, ts in enumerate(slots):
            row: dict[str, Any] = {"ts": ts, "source": ESTIMATE}
            for fld, values in (("pv", pv), ("load", load), ("import", imp), ("export", export), ("bat_charge", charge), ("bat_discharge", discharge)):
                row[f"{fld}_wh"] = round(values[i], 2)
                row[f"{fld}_w"] = round(values[i] / hours, 1)
            row["ev_w"] = 0.0
            if socs is not None:
                row["soc"] = socs[i]
            cols = list(row)
            # an import running at the same time may have written this interval: it wins
            conn.execute(
                f"INSERT INTO samples ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) ON CONFLICT(ts) DO NOTHING",
                [row[c] for c in cols],
            )
            for dev, share in shares.items():
                e = pv[i] * share
                conn.execute(
                    "INSERT INTO inverter_samples (ts, device, power_w, energy_wh, source) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(ts, device) DO NOTHING",
                    (ts, dev, round(e / hours, 1), round(e, 2), ESTIMATE),
                )
            days.add(local_day(ts, zone))
        if record:
            conn.execute(
                "INSERT INTO gaps (source, ts_from, ts_to, start, \"end\", filled, complete) VALUES (?,?,?,?,?,1,?)",
                (record, first, last, json.dumps(start), json.dumps(end), 1 if totals["complete"] else 0),
            )
    from .energy import refresh_day  # late import: energy imports this module

    for day in sorted(days):
        refresh_day(db, day, zone)
    return {
        "from": slots[0],
        "to": slots[-1] + BUCKET,
        "rows": len(slots),
        "complete": totals["complete"],
        "battery_unknown": totals["battery_unknown"],
        "battery": net is not None,
        "pv_wh": round(sum(pv), 1),
        "load_wh": round(sum(load), 1),
        "import_wh": round(sum(imp), 1),
        "export_wh": round(sum(export), 1),
        "bat_charge_wh": round(sum(charge), 1),
        "bat_discharge_wh": round(sum(discharge), 1),
    }


def _battery(pv: list[float], load: list[float], export: list[float], imp: list[float], net: float | None) -> tuple[list[float], list[float]]:
    """Battery per interval (charge, discharge): what closes each interval's balance, bounded
    by the battery's power and scaled so its net over the gap is the measured net. Without a
    known battery nothing is booked."""
    n = len(pv)
    if net is None or not n:
        return [0.0] * n, [0.0] * n
    cap = MAX_BATTERY_W * BUCKET / 3600
    rest = [max(-cap, min(cap, q + e - p - i)) for p, q, e, i in zip(pv, load, export, imp)]
    dis = [max(0.0, r) for r in rest]
    ch = [max(0.0, -r) for r in rest]
    # match the measured net: scale down the side that is too large
    diff = sum(dis) - sum(ch) - net
    if diff > 0 and sum(dis) > 0:
        f = max(0.0, (sum(dis) - diff) / sum(dis))
        dis = [d * f for d in dis]
    elif diff < 0 and sum(ch) > 0:
        f = max(0.0, (sum(ch) + diff) / sum(ch))
        ch = [c * f for c in ch]
    # still off (one side was empty): spread the remainder evenly
    diff = sum(dis) - sum(ch) - net
    if abs(diff) > 0.01:
        if diff < 0:
            dis = [d - diff / n for d in dis]
        else:
            ch = [c + diff / n for c in ch]
    return ch, dis


def _soc_curve(soc0, soc1, charge, discharge, battery_wh, slots, t0, seconds) -> list[float] | None:
    """State of charge at the end of each interval: follows the estimated charging and
    discharging and ends at the measured value (the drift is corrected linearly); without a
    capacity a straight line."""
    if soc0 is None or soc1 is None:
        return None
    soc0, soc1 = float(soc0), float(soc1)
    n = len(slots)
    if battery_wh:
        cum, raw = 0.0, []
        for c, d in zip(charge, discharge):
            cum += (c - d) / battery_wh * 100
            raw.append(cum)
        drift = (soc1 - soc0) - raw[-1]
        return [round(min(100.0, max(0.0, soc0 + r + drift * (i + 1) / n)), 1) for i, r in enumerate(raw)]
    return [round(soc0 + (soc1 - soc0) * min(1.0, max(0.0, (ts + BUCKET - t0) / seconds)), 1) for ts in slots]


# --- after an import ----------------------------------------------------------------------
def refill_after_import(db: Database, zone: ZoneInfo, first: int, last: int, battery_wh: float | None) -> int:
    """An import covering part of a filled gap leaves estimated rows that no longer add up to
    the counter difference: book the gap again around the imported rows."""
    ensure_table(db)
    refilled = 0
    for g in db.query("SELECT * FROM gaps WHERE filled=1 AND ts_to > ? AND ts_from < ? ORDER BY id", (first, last)):
        left = db.one("SELECT COUNT(*) AS n FROM samples WHERE ts >= ? AND ts < ? AND source=?", (g["ts_from"], g["ts_to"], ESTIMATE))
        if not left or not left["n"]:
            continue
        try:
            start, end = json.loads(g["start"]), json.loads(g["end"])
        except ValueError:
            continue
        try:
            fill_gap(db, zone, start, end, battery_wh, replace=True)
            refilled += 1
        except Exception:  # noqa: BLE001 - the import itself stands; the old estimate stays
            log.exception("Lücke nach dem Import nicht neu verteilt")
    return refilled


# --- watcher ------------------------------------------------------------------------------
class GapWatcher:
    """Notices gaps between snapshots (in the running app and across restarts) and fills them
    once the counters after the gap are known. The last known value of every counter is kept
    (a device that missed the last poll before the gap still marks the start), and a gap
    waiting for late devices survives a restart."""

    def __init__(self, db: Database, zone: ZoneInfo, source: str, battery_wh: Callable[[], float | None]):
        self.db = db
        self.zone = zone
        self.source = source
        self.battery_wh = battery_wh
        self.last_ts: float | None = None
        self.known: dict[str, tuple[float, float]] = {}  # key -> (read at, value)
        self.soc: tuple[float, float] | None = None
        # what is saved at each written five-minute row (the restart point)
        self.saved: dict[str, tuple[float, float]] = {}
        self.saved_soc: tuple[float, float] | None = None
        self._loaded = False
        self.gap_end = 0.0  # the restart point never goes back before the newest gap's end
        self.pending: dict[str, Any] | None = None
        # counters of the last written row before a restart without a gap: the first new row
        # starts from them, so the minutes of the restart are not lost
        self.resume: dict[str, float] = {}
        self.filled: list[dict[str, Any]] = []

    def _load(self) -> None:
        try:
            self._read_state()
        except Exception:  # noqa: BLE001 - a damaged restart point must not stop the bookkeeping
            log.exception("Gespeicherte Zählerstände unlesbar, starte ohne")
            self.last_ts, self.known, self.soc, self.pending = None, {}, None, None
        self._loaded = True

    def _read_state(self) -> None:
        ensure_table(self.db)
        point = _meta_get(self.db, f"last_point:{self.source}")
        if _valid_point(point):
            ts = float(point["ts"])
            self.last_ts = ts
            for k, v in point["counters"].items():
                if isinstance(v, list) and len(v) == 2:
                    self.known[k] = (float(v[0]), float(v[1]))
                elif isinstance(v, (int, float)):
                    self.known[k] = (ts, float(v))
            soc = point.get("soc")
            if isinstance(soc, list) and len(soc) == 2:
                self.soc = (float(soc[0]), float(soc[1]))
            self.saved, self.saved_soc = dict(self.known), self.soc
        pending = _meta_get(self.db, f"gap_pending:{self.source}")
        if isinstance(pending, dict) and _valid_point(pending.get("start")) and _valid_point(pending.get("end")):
            self.pending = pending
            self.gap_end = float(pending["end"]["ts"])

    def _start_point(self) -> dict[str, Any]:
        """Counters at the start of a gap: last known values, read shortly before it."""
        ts = self.last_ts or 0.0
        counters = {k: v for k, (t, v) in self.known.items() if ts - t <= STALE}
        soc = self.soc[1] if self.soc and ts - self.soc[0] <= STALE else None
        return {"ts": ts, "counters": counters, "soc": soc}

    def observe(self, ts: float, counters: dict[str, float | None], soc: float | None) -> bool:
        """Feed every snapshot with data; True if a gap starts here (the caller must not
        take counters from before the gap for its next five-minute row)."""
        if not self._loaded:
            self._load()
        clean = {k: float(v) for k, v in counters.items() if v is not None}
        gap = False
        first_call = not getattr(self, "_observed", False)
        self._observed = True
        if self.last_ts is not None and ts < self.last_ts:
            # the clock went back (NTP after a boot without real-time clock): start afresh
            self.last_ts = None
            self.gap_end = 0.0
            if self.pending is not None and float(self.pending["end"]["ts"]) > ts:
                self._finish()
        # a gap: at least one whole five-minute bucket without any snapshot
        if self.last_ts is not None and int(ts // BUCKET * BUCKET) - int(self.last_ts // BUCKET * BUCKET) > BUCKET:
            gap = True
            if self.pending is not None:
                self._finish()  # a new gap while waiting: book the old one with what is there
            self.pending = {"start": self._start_point(), "end": {"ts": ts, "counters": dict(clean), "soc": soc, "read": {}}}
            self.gap_end = ts
            self._save_pending()
        elif self.pending is not None:
            end = self.pending["end"]
            changed = False
            for k, v in clean.items():
                if k not in end["counters"]:
                    end["counters"][k] = v
                    end.setdefault("read", {})[k] = ts
                    changed = True
            if end.get("soc") is None and soc is not None:
                end["soc"] = soc
                changed = True
            if changed:
                self._save_pending()
        if self.pending is not None:
            needed = {k for k in self.pending["start"].get("counters", {}) if k.startswith(COUNTER_PREFIXES)}
            if self.pending["start"].get("soc") is not None:
                needed.add("soc")
            have = set(self.pending["end"]["counters"]) | ({"soc"} if self.pending["end"].get("soc") is not None else set())
            if needed <= have or ts - float(self.pending["end"]["ts"]) >= SETTLE:
                self._finish()
        if first_call and not gap and self.last_ts is not None and ts >= self.last_ts:
            self.resume = {k: v for k, (t, v) in self.known.items() if self.last_ts - t <= STALE}
        self.last_ts = ts
        for k, v in clean.items():
            self.known[k] = (ts, v)
        if soc is not None:
            self.soc = (ts, float(soc))
        return gap

    def continue_from(self, ts: float, counters: dict[str, float | None], soc: float | None) -> None:
        """A handed-over bucket continues the recording up to `ts` (its samples were seen by
        the previous run but its row is not written yet): the next snapshot is measured from
        there, so the bucket's own minutes are not estimated as a gap as well."""
        if not self._loaded:
            self._load()
        if self.last_ts is not None and ts <= self.last_ts:
            return
        self.last_ts = ts
        for k, v in counters.items():
            if isinstance(v, (int, float)):
                self.known[k] = (ts, float(v))
        if soc is not None:
            self.soc = (ts, float(soc))

    def _save_pending(self) -> None:
        try:
            _meta_set(self.db, f"gap_pending:{self.source}", self.pending)
        except Exception:  # noqa: BLE001 - only the restart safety is lost
            log.exception("Offene Lücke nicht gespeichert")

    def _finish(self) -> None:
        pending, self.pending = self.pending, None
        if pending is None:
            return
        result = None
        try:
            try:
                result = fill_gap(self.db, self.zone, pending["start"], pending["end"], self.battery_wh(), record=self.source)
            except Exception:  # noqa: BLE001 - rows written, only the day totals may lag
                if self.db.one("SELECT 1 AS x FROM gaps WHERE source=? AND ts_from >= ?", (self.source, int(float(pending["start"]["ts"])))):
                    log.exception("Tageswerte nach der Schätzung nicht aktualisiert")
                    result = None
                else:
                    raise
            if result and not result["rows"]:
                self.db.execute(
                    "INSERT INTO gaps (source, ts_from, ts_to, start, \"end\", filled, complete) VALUES (?,?,?,?,?,0,?)",
                    (self.source, result["from"], result["to"], json.dumps(pending["start"]), json.dumps(pending["end"]),
                     1 if result.get("complete", True) else 0),
                )
        except Exception:  # noqa: BLE001 - an estimate must never stop the bookkeeping
            log.exception("Lücke nicht geschätzt")
            first = int(float(pending["start"]["ts"]) // BUCKET * BUCKET) + BUCKET
            result = {"from": first, "to": int(float(pending["end"]["ts"]) // BUCKET * BUCKET), "rows": 0, "reason": "ein interner Fehler auftrat"}
        try:
            _meta_set(self.db, f"gap_pending:{self.source}", None)
        except Exception:  # noqa: BLE001
            log.exception("Offene Lücke nicht gelöscht")
        if result:
            self.filled.append(result)

    def persist(self, ts: float, counters: dict[str, float | None], soc: float | None) -> None:
        """Save the restart point when a five-minute row is written: the counters at the end
        of that row, and for devices missing there their last value before it."""
        if ts < self.gap_end:
            return  # the row before a gap closes after the gap was seen: keep the newer point
        for k, v in counters.items():
            if v is not None:
                self.saved[k] = (ts, float(v))
        if soc is not None:
            self.saved_soc = (ts, float(soc))
        try:
            _meta_set(self.db, f"last_point:{self.source}", {
                "ts": ts,
                "counters": {k: [t, v] for k, (t, v) in self.saved.items()},
                "soc": list(self.saved_soc) if self.saved_soc else None,
            })
        except Exception:  # noqa: BLE001 - the five-minute row is written; only the restart point is lost
            log.exception("Zählerstände nicht gespeichert")
