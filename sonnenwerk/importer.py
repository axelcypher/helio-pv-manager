"""Import of Sunny Portal exports (CSV), idempotent.

The Sunny Portal exports energy balances as CSV with German headers, ';' as separator and
decimal commas, either per interval (5/15 minutes, "Tag" view) or per day/month. Column
names vary between plants and portal versions, so columns are matched by keywords and units
read from the header ("[kWh]", "[W]", ...). The person sees the detected mapping before
anything is written.

Idempotency: a file already imported (same SHA-256) is refused; rows are upserted per
interval or day, and never replace rows measured by the app itself (source live/sim).
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .db import Database
from .energy import refresh_day, split_ev, write_sample
from .timeutil import BUCKET, local_day

# target field -> keyword patterns (lowercase); first match wins, order matters
FIELD_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("soc", ("ladezustand", "soc", "state of charge")),
    ("bat_discharge", ("batterieentladung", "entladung", "battery discharg", "discharge")),
    ("bat_charge", ("batterieladung", "batterie-ladung", "battery charg", "ladung")),
    ("ev", ("wallbox", "e-auto", "elektroauto", "ladestation", "ev charg")),
    ("export", ("netzeinspeisung", "einspeisung", "feed-in", "grid feed")),
    ("import", ("netzbezug", "bezug", "grid consumption", "purchased", "external energy supply")),
    ("self", ("direktverbrauch", "eigenverbrauch", "self-consumption", "self consumption", "direct consumption")),
    ("load", ("gesamtverbrauch", "verbrauch", "consumption", "load")),
    ("pv", ("pv-erzeugung", "pv erzeugung", "erzeugung", "ertrag", "pv generation", "generation", "yield", "pv")),
]
SKIP_PATTERNS = ("quote", "rate", "prozent", "%", "autarkie", "co2", "vermieden", "prognose", "forecast")
# a column that contains one of these never maps to the field
EXCLUDE: dict[str, tuple[str, ...]] = {
    "bat_charge": ("entlad", "discharg"),
    "load": ("direkt", "eigen", "self", "direct"),
    "pv": ("prognose", "forecast"),
}


class ImportError_(Exception):
    pass


def _num(text: str, german: bool = False) -> float | None:
    """German files (';' separated) use '.' only as thousands separator."""
    t = (text or "").strip().replace("\xa0", "").replace(" ", "")
    if not t or t in {"-", "--", "n/a", "NaN"}:
        return None
    if german and "," not in t and re.fullmatch(r"-?\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    elif "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") else t.replace(",", "")
    elif "," in t:
        t = t.replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None


def _unit(header: str) -> str | None:
    m = re.search(r"\[\s*([kKmM]?W[h]?)\s*\]|\(\s*([kKmM]?W[h]?)\s*\)|\b(kWh|Wh|kW|W|MWh)\b", header)
    if not m:
        return "%" if "%" in header else None
    return next(g for g in m.groups() if g)


def _factor(unit: str | None) -> tuple[float, bool]:
    """-> (factor to W or Wh, is_energy)"""
    u = (unit or "").lower()
    return {
        "mwh": (1e6, True),
        "kwh": (1000.0, True),
        "wh": (1.0, True),
        "kw": (1000.0, False),
        "w": (1.0, False),
    }.get(u, (1000.0, True))


def _parse_when(text: str) -> tuple[datetime | date | None, str]:
    t = text.strip().strip('"')
    for fmt, kind in (
        ("%d.%m.%Y %H:%M:%S", "dt"), ("%d.%m.%Y %H:%M", "dt"), ("%d.%m.%y %H:%M", "dt"),
        ("%Y-%m-%d %H:%M:%S", "dt"), ("%Y-%m-%dT%H:%M:%S", "dt"), ("%Y-%m-%d %H:%M", "dt"),
        ("%m/%d/%Y %I:%M %p", "dt"), ("%m/%d/%Y %H:%M", "dt"),
        ("%d.%m.%Y", "d"), ("%d.%m.%y", "d"), ("%Y-%m-%d", "d"), ("%m/%d/%Y", "d"),
        ("%m.%Y", "m"), ("%m/%Y", "m"), ("%Y-%m", "m"), ("%b %Y", "m"),
    ):
        try:
            v = datetime.strptime(t, fmt)
        except ValueError:
            continue
        return (v if kind == "dt" else v.date()), kind
    m = re.match(r"^(\d{1,2}):(\d{2})(?:\s*-\s*\d{1,2}:\d{2})?$", t)
    if m:
        return None, "time"
    return None, ""


def detect(content: bytes) -> dict[str, Any]:
    text = content.decode("utf-8-sig", errors="replace")
    if text.count("�") > 5:
        text = content.decode("latin-1")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise ImportError_("Datei ist leer")
    delim = max((";", ",", "\t"), key=lambda d: sum(ln.count(d) for ln in lines[:20]))
    rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
    # header: the last row before the first row whose first cell parses as a date/time
    header_idx = None
    for i, r in enumerate(rows):
        if r and _parse_when(r[0])[1] in ("dt", "d", "m") or (len(r) > 1 and _parse_when(r[0])[1] == "d" and _parse_when(r[1])[1] == "time"):
            header_idx = i - 1
            break
    if header_idx is None or header_idx < 0:
        raise ImportError_("Keine Datums-Spalte gefunden (erwartet z. B. 28.11.2026 oder 28.11.2026 12:05)")
    header = rows[header_idx]
    data = [r for r in rows[header_idx + 1 :] if r and _parse_when(r[0])[1]]
    time_col = 1 if len(header) > 1 and data and _parse_when(data[0][1] if len(data[0]) > 1 else "")[1] == "time" else None
    mapping: dict[int, dict[str, Any]] = {}
    used: set[str] = set()
    for col, name in enumerate(header):
        if col == 0 or col == time_col:
            continue
        low = name.lower()
        if any(s in low for s in SKIP_PATTERNS) and "ladezustand" not in low and "soc" not in low:
            continue
        for fld, pats in FIELD_PATTERNS:
            if fld in used:
                continue
            if any(p in low for p in pats) and not any(x in low for x in EXCLUDE.get(fld, ())):
                unit = _unit(name)
                if fld == "soc":
                    mapping[col] = {"field": fld, "header": name, "unit": "%", "factor": 1.0, "energy": False}
                else:
                    f, energy = _factor(unit)
                    mapping[col] = {"field": fld, "header": name, "unit": unit or "kWh?", "factor": f, "energy": energy}
                used.add(fld)
                break
    if not mapping:
        raise ImportError_("Keine bekannte Spalte erkannt (Erzeugung, Verbrauch, Netzbezug, Einspeisung, Batterie …)")
    # resolution
    first_kind = _parse_when(data[0][0])[1] if data else ""
    if time_col is not None:
        kind = "interval"
    elif first_kind == "dt":
        kind = "interval"
    elif first_kind == "m":
        kind = "month"
    else:
        kind = "day"
    return {
        "delimiter": delim,
        "header_row": header_idx,
        "time_col": time_col,
        "kind": kind,
        "columns": [{"col": c, **m} for c, m in sorted(mapping.items())],
        "rows": len(data),
        "sample": data[:5],
        "_data": data,
    }


def _interval_minutes(stamps: list[datetime]) -> int:
    diffs = sorted((b - a).total_seconds() / 60 for a, b in zip(stamps, stamps[1:]) if b > a)
    return int(diffs[len(diffs) // 2]) if diffs else 5


def run_import(db: Database, content: bytes, filename: str, zone: ZoneInfo, commit: bool = True) -> dict[str, Any]:
    sha = hashlib.sha256(content).hexdigest()
    info = detect(content)
    data = info.pop("_data")
    existing = db.one("SELECT ts, filename FROM imports WHERE sha256=?", (sha,))
    info["already_imported"] = bool(existing)
    if existing:
        info["already_imported_at"] = existing["ts"]
    cols = info["columns"]
    records: list[dict[str, Any]] = []
    for r in data:
        when, kind = _parse_when(r[0])
        if info["time_col"] is not None and len(r) > info["time_col"]:
            m = re.match(r"^(\d{1,2}):(\d{2})", r[info["time_col"]].strip())
            if m and isinstance(when, date):
                hour, minute = int(m.group(1)), int(m.group(2))
                # "24:00" ends the day: midnight of the next day
                when = datetime(when.year, when.month, when.day) + timedelta(hours=hour, minutes=minute)
        rec: dict[str, Any] = {"when": when}
        for c in cols:
            if c["col"] < len(r):
                v = _num(r[c["col"]], german=info["delimiter"] == ";")
                if v is not None:
                    rec[c["field"]] = (v * c["factor"], c["energy"])
        records.append(rec)
    info["first"] = str(records[0]["when"]) if records else None
    info["last"] = str(records[-1]["when"]) if records else None
    if not commit or existing:
        return info
    written = _write(db, info["kind"], records, zone)
    db.execute(
        "INSERT INTO imports (sha256, filename, ts, kind, rows, first, last) VALUES (?,?,?,?,?,?,?)",
        (sha, filename, int(time.time()), info["kind"], written, info["first"], info["last"]),
    )
    info["written"] = written
    return info


def _local_ts(when: datetime, zone: ZoneInfo, previous: int | None) -> int:
    """Local wall time -> epoch. In the repeated hour at the end of summer time the second
    occurrence (fold=1) is taken once the first one was used."""
    ts = int(when.replace(tzinfo=zone, fold=0).timestamp())
    if previous is not None and ts <= previous:
        later = int(when.replace(tzinfo=zone, fold=1).timestamp())
        if later > previous:
            return later
    return ts


def _write(db: Database, kind: str, records: list[dict[str, Any]], zone: ZoneInfo) -> int:
    measured = lambda table, key, val: db.one(f"SELECT source FROM {table} WHERE {key}=? AND source NOT IN ('import', 'import_month')", (val,))  # noqa: E731
    if kind == "interval":
        return _write_intervals(db, records, zone, measured)
    if kind == "month":
        return _write_months(db, records)
    written = 0
    with db.tx():
        for rec in records:
            when = rec["when"]
            day = when.isoformat() if isinstance(when, date) and not isinstance(when, datetime) else None
            if day is None or measured("daily", "day", day):
                continue
            # daily values replace a monthly total imported earlier for the same month
            db.execute("DELETE FROM daily WHERE day=? AND source='import_month'", (day[:8] + "01",))
            vals = {fld: rec[fld][0] for fld in ("pv", "load", "import", "export", "bat_charge", "bat_discharge", "ev", "self") if fld in rec}
            if "load" not in vals and "self" in vals and "import" in vals:
                vals["load"] = vals["self"] + vals["import"]
            cols = [f"{k}_wh" for k in vals if k != "self"]
            values = [round(vals[k], 1) for k in vals if k != "self"]
            if not cols:
                continue
            db.execute(
                f"INSERT INTO daily (day, {', '.join(cols + ['source'])}) VALUES (?, {', '.join('?' for _ in cols)}, 'import') "
                f"ON CONFLICT(day) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in cols)}, source='import'",
                [day] + values,
            )
            written += 1
    return written


def _write_intervals(db: Database, records: list[dict[str, Any]], zone: ZoneInfo, measured) -> int:
    stamps = [r["when"] for r in records if isinstance(r["when"], datetime)]
    minutes = max(1, _interval_minutes(stamps))
    hours = minutes / 60
    buckets: dict[int, dict[str, float]] = {}
    socs: dict[int, float] = {}
    previous: int | None = None
    used = 0
    for rec in records:
        when = rec["when"]
        if not isinstance(when, datetime):
            continue
        # Sunny Portal labels an interval by its end time in "Tag" exports
        end_ts = _local_ts(when, zone, previous)
        previous = end_ts
        start = end_ts - minutes * 60
        energies = {}
        for fld in ("pv", "load", "import", "export", "bat_charge", "bat_discharge", "ev", "self"):
            if fld in rec:
                v, is_energy = rec[fld]
                energies[fld] = v if is_energy else v * hours
        if "load" not in energies and "self" in energies and "import" in energies:
            energies["load"] = energies["self"] + energies["import"]
        if "load" not in energies and "pv" in energies:
            energies["load"] = max(0.0, energies.get("pv", 0) + energies.get("import", 0) + energies.get("bat_discharge", 0) - energies.get("export", 0) - energies.get("bat_charge", 0))
        energies.pop("self", None)
        used += 1
        # spread over the five-minute buckets it covers (intervals shorter than five minutes
        # are summed into their bucket)
        parts = max(1, minutes * 60 // BUCKET)
        for p in range(parts):
            ts = (start + p * BUCKET) // BUCKET * BUCKET
            acc = buckets.setdefault(ts, {})
            for fld, v in energies.items():
                acc[fld] = acc.get(fld, 0.0) + v / parts
            if "soc" in rec:
                socs[ts] = rec["soc"][0]
    days: set[str] = set()
    with db.tx():
        for ts, energies in sorted(buckets.items()):
            if measured("samples", "ts", ts):
                continue
            row: dict[str, Any] = {"ts": ts, "source": "import"}
            for fld, v in energies.items():
                row[f"{fld}_wh"] = round(v, 2)
                row[f"{fld}_w"] = round(v / (BUCKET / 3600), 1)
            if ts in socs:
                row["soc"] = socs[ts]
            ev_pv, ev_bat = split_ev(row.get("pv_wh", 0), row.get("load_wh", 0), row.get("ev_wh", 0), row.get("bat_discharge_wh", 0))
            row["ev_pv_wh"], row["ev_bat_wh"] = round(ev_pv, 2), round(ev_bat, 2)
            write_sample(db, row)
            days.add(local_day(ts, zone))
        for day in days:
            refresh_day(db, day, zone)
    return used


def _write_months(db: Database, records: list[dict[str, Any]]) -> int:
    """Monthly totals: stored as one daily row on the 1st (source import_month), only for
    months without any daily rows, so nothing is counted twice."""
    written = 0
    with db.tx():
        for rec in records:
            when = rec["when"]
            if not isinstance(when, date):
                continue
            first = when.replace(day=1)
            nxt = (first + timedelta(days=32)).replace(day=1)
            if db.one(
                "SELECT 1 AS x FROM daily WHERE day >= ? AND day < ? AND NOT (day = ? AND source = 'import_month')",
                (first.isoformat(), nxt.isoformat(), first.isoformat()),
            ):
                continue
            vals = {fld: rec[fld][0] for fld in ("pv", "load", "import", "export", "bat_charge", "bat_discharge", "ev") if fld in rec}
            if not vals:
                continue
            cols = [f"{k}_wh" for k in vals]
            db.execute(
                f"INSERT INTO daily (day, {', '.join(cols + ['source'])}) VALUES (?, {', '.join('?' for _ in cols)}, 'import_month') "
                f"ON CONFLICT(day) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in cols)}, source='import_month'",
                [first.isoformat()] + [round(v, 1) for v in vals.values()],
            )
            written += 1
    return written
