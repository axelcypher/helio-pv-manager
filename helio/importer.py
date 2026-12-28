"""Import of Sunny Portal exports (CSV), idempotent.

The Sunny Portal exports energy balances as CSV with German headers, ';' as separator and
decimal commas, either per interval (5/15 minutes, "Tag" view) or per day/month. Column
names vary between plants and portal versions, so columns are matched by keywords and units
read from the header ("[kWh]", "[W]", ...). The person sees the detected mapping before
anything is written.

Idempotency: a file already imported (same SHA-256, and it changed something) is refused; rows are upserted per
interval or day, and never replace rows measured by the app itself (source live/sim).
Rows Helio estimated from the device counters after a recording gap (source "estimate",
see gaps.py) are replaced: the export carries the real course.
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

from .db import ENERGY_FIELDS, Database
from .energy import refresh_day, split_ev, write_sample
from .gaps import ESTIMATE, refill_after_import
from .months import MONTH_TOTAL, month_days, store_month_total
from .timeutil import BUCKET, day_bounds, local_day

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


# ennexOS ("Analyse Pro") exports name every column "<measure> [<unit>] / <device>", where the
# device is the plant itself, the Home Manager or one inverter, e.g.
# "Leistung Netzbezug [kW] / Home Manager 2.0" or "Leistung [kW] / SB3.0-1AV-41 001".
ENNEXOS_COLUMN = re.compile(r"^(?P<measure>.*?)\s*\[(?P<unit>[^\]]+)\]\s*/\s*(?P<device>.+?)\s*$")
PV_MEASURES = {"leistung", "pv-leistung", "pv-erzeugung", "erzeugung", "ertrag", "energie", "pv-ertrag", "gesamtertrag"}


def model_token(name: str) -> str | None:
    """'SB3.0-1AV-41 001' and 'Sunny Boy 3.0' -> 'sb3.0'; 'STP8.0-3SE-40 003' -> 'stp8.0'."""
    low = (name or "").lower()
    for long, short in (("sunny boy storage", "sbs"), ("sunny tripower", "stp"), ("sunny boy", "sb"), ("sunny island", "si")):
        low = low.replace(long, short)
    m = re.search(r"\b(sbs|stp|sb|si)\s*(\d+(?:[.,]\d)?)", low)
    return f"{m.group(1)}{m.group(2).replace(',', '.')}" if m else None


def _inverter_id(label: str, known: dict[str, str]) -> str:
    """Configured inverter whose name has the same model, else a stable id from the label."""
    token = model_token(label)
    if token:
        for dev_id, name in known.items():
            if model_token(name) == token or model_token(dev_id) == token:
                return dev_id
    if token:
        return token.replace(".", "")  # "stp8.0" -> "stp80", the id scheme of the device list
    return re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:32] or "wechselrichter"


def _ennexos_columns(header: list[str], plant: str | None, known: dict[str, str]) -> tuple[list[dict[str, Any]], list[str]] | None:
    parsed = {c: ENNEXOS_COLUMN.match(h.strip()) for c, h in enumerate(header) if c > 0}
    if not parsed or sum(1 for m in parsed.values() if m) < max(2, len(parsed) // 2):
        return None
    devices = [m.group("device") for m in parsed.values() if m]
    if not plant:
        # the plant column comes first in every profile
        plant = devices[0]
    cols: list[dict[str, Any]] = []
    ignored: list[str] = []
    grid: dict[str, list[tuple[int, dict[str, Any]]]] = {"import": [], "export": []}
    for col, m in parsed.items():
        name = header[col].strip()
        if not m:
            ignored.append(name)
            continue
        measure = re.sub(r"\s+", " ", m.group("measure").lower()).strip()
        device = m.group("device")
        unit = m.group("unit").strip()
        at_plant = device == plant
        f, energy = _factor(unit)
        base = {"col": col, "header": name, "unit": unit, "factor": f, "energy": energy}
        if "ladezustand" in measure:
            cols.append({**base, "field": "soc", "unit": "%", "factor": 1.0, "energy": False, "combine": "avg"})
        elif "batterie" in measure and ("bezug" in measure or ("ladung" in measure and "entladung" not in measure)):
            cols.append({**base, "field": "bat_charge", "combine": "sum"})
        elif "batterie" in measure and ("einspeisung" in measure or "entladung" in measure):
            cols.append({**base, "field": "bat_discharge", "combine": "sum"})
        elif "netzbezug" in measure:
            grid["import"].append((0 if at_plant else 1, {**base, "field": "import"}))
        elif "netzeinspeisung" in measure:
            grid["export"].append((0 if at_plant else 1, {**base, "field": "export"}))
        elif measure in PV_MEASURES or measure.startswith("leistung pv") or measure.startswith("pv-"):
            if at_plant:
                cols.append({**base, "field": "pv"})
            else:
                dev = _inverter_id(device, known)
                cols.append({**base, "field": "inverter", "device": dev, "device_label": device})
        elif at_plant and ("gesamtverbrauch" in measure or measure in ("verbrauch", "leistung verbrauch")):
            cols.append({**base, "field": "load"})
        else:
            ignored.append(name)
    # grid values exist twice (plant and Home Manager): the plant column wins, the other is
    # only shown as ignored so nothing is counted twice
    for options in grid.values():
        options.sort(key=lambda x: (x[0], x[1]["col"]))
        if options:
            cols.append(options[0][1])
            ignored.extend(o[1]["header"] for o in options[1:])
    if not any(c["field"] == "pv" for c in cols) and any(c["field"] == "inverter" for c in cols):
        cols.append({"col": None, "header": "Summe der Wechselrichter", "unit": "", "factor": 1.0, "energy": False, "field": "pv", "derived": True})
    cols.sort(key=lambda c: (c["col"] is None, c["col"] or 0))
    return cols, ignored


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
    m24 = re.fullmatch(r"(\d{1,2}\.\d{1,2}\.\d{2,4})\s+24:00(?::00)?", t)
    if m24:
        # "dd.mm.yyyy 24:00" ends the day: midnight of the next day
        day, kind = _parse_when(m24.group(1))
        if kind == "d" and isinstance(day, date):
            return datetime(day.year, day.month, day.day) + timedelta(days=1), "dt"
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


def detect(content: bytes, inverters: dict[str, str] | None = None) -> dict[str, Any]:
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
    meta = {r[0].strip(): r[1].strip() for r in rows[:header_idx] if len(r) > 1 and r[0].strip()}
    ennexos = None if time_col is not None else _ennexos_columns(header, meta.get("Name der Anlage") or None, inverters or {})
    if ennexos is not None:
        columns, ignored = ennexos
        if not any(c["field"] != "inverter" for c in columns):
            raise ImportError_("Keine bekannte Spalte erkannt (Leistung, Netzbezug, Einspeisung, Batterie …)")
        first_kind = _parse_when(data[0][0])[1] if data else ""
        return {
            "delimiter": delim,
            "header_row": header_idx,
            "time_col": None,
            "format": "ennexos",
            "plant": meta.get("Name der Anlage"),
            "kind": {"dt": "interval", "m": "month"}.get(first_kind, "day"),
            "columns": columns,
            "ignored": ignored,
            "rows": len(data),
            "sample": data[:5],
            "_data": data,
        }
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
        "format": "generic",
        "columns": [{"col": c, **m} for c, m in sorted(mapping.items())],
        "ignored": [],
        "rows": len(data),
        "sample": data[:5],
        "_data": data,
    }


def _interval_minutes(stamps: list[datetime]) -> int:
    diffs = sorted((b - a).total_seconds() / 60 for a, b in zip(stamps, stamps[1:]) if b > a)
    return int(diffs[len(diffs) // 2]) if diffs else 5


def run_import(
    db: Database, content: bytes, filename: str, zone: ZoneInfo, commit: bool = True, inverters: dict[str, str] | None = None,
    battery_wh: float | None = None,
) -> dict[str, Any]:
    """inverters: configured inverter ids -> names, to file per-inverter columns under them;
    battery_wh: capacity, to rebalance estimated gaps an import covers only partly."""
    sha = hashlib.sha256(content).hexdigest()
    info = detect(content, inverters)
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
        avg: dict[str, list[float]] = {}
        for c in cols:
            if c["col"] is None or c["col"] >= len(r):
                continue
            v = _num(r[c["col"]], german=info["delimiter"] == ";")
            if v is None:
                continue
            v *= c["factor"]
            fld = c["field"]
            if fld == "inverter":
                rec.setdefault("inverters", {})[c["device"]] = (v, c["energy"])
            elif c.get("combine") == "sum" and fld in rec:
                rec[fld] = (rec[fld][0] + v, c["energy"])
            elif c.get("combine") == "avg":
                avg.setdefault(fld, []).append(v)
            else:
                rec[fld] = (v, c["energy"])
        for fld, vals in avg.items():
            rec[fld] = (sum(vals) / len(vals), False)
        if any(c.get("derived") and c["field"] == "pv" for c in cols) and rec.get("inverters"):
            invs = list(rec["inverters"].values())
            rec["pv"] = (sum(v for v, _ in invs), invs[0][1])
        records.append(rec)
    info["inverters"] = sorted({c["device"] for c in cols if c["field"] == "inverter"})
    info["first"] = str(records[0]["when"]) if records else None
    info["last"] = str(records[-1]["when"]) if records else None
    if not commit or existing:
        return info
    written = _write(db, info["kind"], records, zone, battery_wh)
    if written:  # a file without any effect may be imported later
        db.execute(
            "INSERT INTO imports (sha256, filename, ts, kind, rows, first, last) VALUES (?,?,?,?,?,?,?)",
            (sha, filename, int(time.time()), info["kind"], written, info["first"], info["last"]),
        )
    info["written"] = written
    return info


def _local_ts(when: datetime, zone: ZoneInfo, previous: int | None, step: int = 0) -> int:
    """Local wall time -> epoch. In the repeated hour at the end of summer time the second
    occurrence (fold=1) is taken once the first one was used. step: length of an interval, s."""
    ts = int(when.replace(tzinfo=zone, fold=0).timestamp())
    if previous is not None and ts - previous == step + 3600:
        # the label moved on by one step but the clock went back in between: the last interval of
        # summer time, labelled 03:00 instead of 02:00
        offset = lambda t: datetime.fromtimestamp(t, zone).utcoffset()  # noqa: E731
        if offset(previous) - offset(ts) == timedelta(hours=1):
            return ts - 3600
    if previous is not None and ts <= previous:
        later = int(when.replace(tzinfo=zone, fold=1).timestamp())
        if later > previous:
            return later
    return ts


def _energies(rec: dict[str, Any], fields: tuple[str, ...], start: int, end: int) -> dict[str, float]:
    """The energies of a daily or monthly line, Wh; a column in kW is the mean power of [start, end)."""
    return {fld: rec[fld][0] if rec[fld][1] else rec[fld][0] * (end - start) / 3600 for fld in fields if fld in rec}


def _write(db: Database, kind: str, records: list[dict[str, Any]], zone: ZoneInfo, battery_wh: float | None = None) -> int:
    measured = lambda table, key, val: db.one(f"SELECT source FROM {table} WHERE {key}=? AND source NOT IN ('import', 'import_month', '{ESTIMATE}')", (val,))  # noqa: E731
    if kind == "interval":
        return _write_intervals(db, records, zone, measured, battery_wh)
    if kind == "month":
        return _write_months(db, records, zone)
    written = 0
    replaced: list[tuple[int, int]] = []
    with db.tx():
        for rec in records:
            when = rec["when"]
            day = when.isoformat() if isinstance(when, date) and not isinstance(when, datetime) else None
            if day is None or measured("daily", "day", day):
                continue
            start, end = day_bounds(day, zone)
            vals = _energies(rec, ("pv", "load", "import", "export", "bat_charge", "bat_discharge", "ev", "self"), start, end)
            if "load" not in vals and "self" in vals and "import" in vals:
                vals["load"] = vals["self"] + vals["import"]
            cols = [f"{k}_wh" for k in vals if k != "self"]
            values = [round(vals[k], 1) for k in vals if k != "self"]
            if not cols:
                continue  # an empty line replaces nothing
            # a day Helio only estimated: the imported value replaces its estimated rows
            for table in ("samples", "inverter_samples", "input_samples"):
                db.execute(f"DELETE FROM {table} WHERE ts >= ? AND ts < ? AND source=?", (start, end, ESTIMATE))
            for table in ("inverter_daily", "input_daily"):
                db.execute(f"DELETE FROM {table} WHERE day=? AND source=?", (day, ESTIMATE))
            replaced.append((start, end))
            # daily values replace a monthly total imported earlier for the same month
            db.execute("DELETE FROM daily WHERE day=? AND source='import_month'", (day[:8] + "01",))
            db.execute("DELETE FROM month_totals WHERE month=?", (day[:7],))
            db.execute(
                f"INSERT INTO daily (day, {', '.join(cols + ['source'])}) VALUES (?, {', '.join('?' for _ in cols)}, 'import') "
                f"ON CONFLICT(day) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in cols)}, source='import'",
                [day] + values,
            )
            written += 1
    if replaced:
        # the other days of estimated gaps that reached into these days: book them anew (once)
        refill_after_import(db, zone, min(a for a, _ in replaced), max(b for _, b in replaced), battery_wh)
    return written


def _write_intervals(db: Database, records: list[dict[str, Any]], zone: ZoneInfo, measured, battery_wh: float | None = None) -> int:
    stamps = [r["when"] for r in records if isinstance(r["when"], datetime)]
    minutes = max(1, _interval_minutes(stamps))
    hours = minutes / 60
    buckets: dict[int, dict[str, float]] = {}
    socs: dict[int, float] = {}
    inverter_buckets: dict[int, dict[str, float]] = {}
    previous: int | None = None
    covers: list[list[int]] = []  # the five-minute rows each line of the file goes to
    booked: set[int] = set()
    # the interval still running (and anything later) belongs to the live recording: an
    # import row there would be added to what the leader books when it closes the bucket
    open_from = int(time.time()) // BUCKET * BUCKET
    for rec in records:
        when = rec["when"]
        if not isinstance(when, datetime):
            continue
        # Sunny Portal labels an interval by its end time in "Tag" exports
        end_ts = _local_ts(when, zone, previous, minutes * 60)
        previous = end_ts
        start = end_ts - minutes * 60
        if len(rec) == 1:
            continue  # only empty cells: they say nothing, least of all zero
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
        inv_e = {dev: (v if is_energy else v * hours) for dev, (v, is_energy) in rec.get("inverters", {}).items()}
        # spread over the five-minute buckets it covers (intervals shorter than five minutes
        # are summed into their bucket)
        parts = max(1, minutes * 60 // BUCKET)
        covers.append([(start + p * BUCKET) // BUCKET * BUCKET for p in range(parts)])
        for p in range(parts):
            ts = (start + p * BUCKET) // BUCKET * BUCKET
            if ts >= open_from:
                continue
            acc = buckets.setdefault(ts, {})
            for fld, v in energies.items():
                acc[fld] = acc.get(fld, 0.0) + v / parts
            inv_acc = inverter_buckets.setdefault(ts, {})
            for dev, v in inv_e.items():
                inv_acc[dev] = inv_acc.get(dev, 0.0) + v / parts
            if "soc" in rec:
                socs[ts] = rec["soc"][0]
    # one short transaction per day (not one for the whole file): with several replicas the
    # leader books every few seconds under the same write lock and must not wait for minutes
    by_day: dict[str, list[int]] = {}
    for ts in sorted(buckets):
        by_day.setdefault(local_day(ts, zone), []).append(ts)
    for day, stamps in by_day.items():
        with db.tx():
            for ts in stamps:
                energies = buckets[ts]
                if measured("samples", "ts", ts):
                    continue
                # an estimated row goes as a whole, also the fields the export does not carry
                for table in ("samples", "inverter_samples", "input_samples"):
                    db.execute(f"DELETE FROM {table} WHERE ts=? AND source=?", (ts, ESTIMATE))
                row: dict[str, Any] = {"ts": ts, "source": "import"}
                for fld, v in energies.items():
                    row[f"{fld}_wh"] = round(v, 2)
                    row[f"{fld}_w"] = round(v / (BUCKET / 3600), 1)
                if ts in socs:
                    row["soc"] = socs[ts]
                ev_pv, ev_bat = split_ev(row.get("pv_wh", 0), row.get("load_wh", 0), row.get("ev_wh", 0), row.get("bat_discharge_wh", 0))
                row["ev_pv_wh"], row["ev_bat_wh"] = round(ev_pv, 2), round(ev_bat, 2)
                invs = {dev: (round(v, 2), round(v / (BUCKET / 3600), 1)) for dev, v in inverter_buckets.get(ts, {}).items()}
                write_sample(db, row, invs)
                booked.add(ts)
            refresh_day(db, day, zone)
    if buckets:
        # estimated gaps this import covered only partly: book their rest again
        refill_after_import(db, zone, min(buckets), max(buckets) + BUCKET, battery_wh)
    return sum(1 for stamps in covers if not booked.isdisjoint(stamps))


def _write_months(db: Database, records: list[dict[str, Any]], zone: ZoneInfo) -> int:
    """Monthly totals: stored as one daily row on the 1st (source import_month); in a month with
    finer values only the rest counts (months.py), so nothing is counted twice."""
    written = 0
    now = int(time.time())
    with db.tx():
        for rec in records:
            when = rec["when"]
            if not isinstance(when, date):
                continue
            month = when.isoformat()[:7]
            first, nxt = month_days(month)
            fields = ("pv", "load", "import", "export", "bat_charge", "bat_discharge", "ev")
            vals = {f"{k}_wh": round(v, 1) for k, v in _energies(rec, fields, day_bounds(first, zone)[0], day_bounds(nxt, zone)[0]).items()}
            if not vals:
                continue
            finer = db.query("SELECT day, source FROM daily WHERE day >= ? AND day < ? AND source <> ?", (first, nxt, MONTH_TOTAL))
            if finer:
                if _month_is_known(db, finer, first, nxt, zone, now):
                    continue
                known = db.one("SELECT * FROM month_totals WHERE month=?", (month,)) or db.one("SELECT * FROM daily WHERE day=? AND source=?", (first, MONTH_TOTAL)) or {}
                store_month_total(db, month, {f: known.get(f) or 0.0 for f in ENERGY_FIELDS} | vals, now, zone)
            else:
                db.execute("DELETE FROM month_totals WHERE month=?", (month,))
                db.execute(
                    f"INSERT INTO daily (day, {', '.join(vals)}, source) VALUES (?, {', '.join('?' for _ in vals)}, 'import_month') "
                    f"ON CONFLICT(day) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in vals)}, source='import_month'",
                    [first] + list(vals.values()),
                )
            written += 1
    return written


def _month_is_known(db: Database, finer: list[dict[str, Any]], first: str, nxt: str, zone: ZoneInfo, now: int) -> bool:
    """A month whose total adds nothing: it has imported daily values (they replace a total), it
    is simulated, or Helio itself recorded every day of it up to now."""
    sources = {r["day"]: r["source"] for r in finer}
    if "sim" in sources.values():
        return True
    rows = {}
    for day in sources:
        start, end = day_bounds(day, zone)
        rows[day] = db.one("SELECT COUNT(*) AS n FROM samples WHERE ts >= ? AND ts < ?", (start, end))["n"] / ((end - start) / BUCKET)
        if sources[day] == "import" and not rows[day]:
            return True
    if set(sources.values()) == {"import"}:
        return False
    day = first
    while day < nxt and day_bounds(day, zone)[1] <= now:
        # days without five-minute rows: deleted after the retention period
        if day not in sources or 0 < rows[day] < 0.95:
            return False
        day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    return True
