"""Imported monthly totals of months that also have finer values.

A monthly total alone is one daily row on the 1st (source import_month). As soon as finer
values of the same month come in, the total moves to `month_totals`, and only its rest counts
on top of the days: total minus what the days hold, per field, never below zero. So the month
keeps its sum, whatever comes first and however often it is imported.

The total says nothing about the time after its import (`until`): what Helio measures later in
a running month counts in full.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .db import ENERGY_FIELDS, Database
from .timeutil import day_bounds

MONTH_TOTAL = "import_month"


def month_days(month: str) -> tuple[str, str]:
    """First day of a month "YYYY-MM" and of the next one."""
    first = date.fromisoformat(month + "-01")
    return first.isoformat(), (first + timedelta(days=32)).replace(day=1).isoformat()


def _imported_at(db: Database, first: str, zone: ZoneInfo) -> int:
    """When the total stored as a daily row was imported (without a trace: after its month)."""
    row = db.one(
        "SELECT MAX(ts) AS ts FROM imports WHERE kind='month' AND ((first <= ? AND last >= ?) OR (last <= ? AND first >= ?))", (first,) * 4)
    return int(row["ts"]) if row and row["ts"] is not None else day_bounds(month_days(first[:7])[1], zone)[0]


def split_month_total(db: Database, day: str, zone: ZoneInfo) -> None:
    """Before a day is booked: a monthly total stored as a daily row makes room for it."""
    first = day[:8] + "01"
    row = db.one("SELECT * FROM daily WHERE day=? AND source=?", (first, MONTH_TOTAL))
    if not row:
        return
    until = _imported_at(db, first, zone)
    if day != first and day_bounds(day, zone)[0] >= until:
        return  # after the total: counts on top of it
    store_month_total(db, first[:7], {f: row[f] for f in ENERGY_FIELDS}, until, zone)


def store_month_total(db: Database, month: str, totals: dict[str, float], until: int, zone: ZoneInfo) -> None:
    cols = ["until"] + list(totals)
    db.execute(
        f"INSERT INTO month_totals (month, {', '.join(cols)}) VALUES (?, {', '.join('?' for _ in cols)}) "
        f"ON CONFLICT(month) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in cols)}",
        [month, until] + list(totals.values()),
    )
    db.execute("DELETE FROM daily WHERE day=? AND source=?", (month + "-01", MONTH_TOTAL))
    settle_month(db, month, zone)


def settle_month(db: Database, month: str, zone: ZoneInfo) -> None:
    """Compute the rest of a monthly total anew from the days of its month."""
    total = db.one("SELECT * FROM month_totals WHERE month=?", (month,))
    if not total:
        return
    finer = dict.fromkeys(ENERGY_FIELDS, 0.0)
    for row in db.query("SELECT * FROM daily WHERE day >= ? AND day < ? AND source NOT IN ('sim', ?)", (*month_days(month), MONTH_TOTAL)):
        start, end = day_bounds(row["day"], zone)
        if start >= total["until"]:
            continue
        if end > total["until"]:
            # the day of the import: only what was before it
            part = db.one(
                "SELECT COUNT(*) AS n, " + ", ".join(f"COALESCE(SUM(CASE WHEN ts < ? THEN {f} END),0) AS {f}" for f in ENERGY_FIELDS)
                + " FROM samples WHERE ts >= ? AND ts < ? AND source <> 'sim'",
                [total["until"]] * len(ENERGY_FIELDS) + [start, end],
            )
            row = part if part["n"] else row
        for f in ENERGY_FIELDS:
            finer[f] += row[f] or 0.0
    db.execute(
        f"UPDATE month_totals SET {', '.join(f'rest_{f}=?' for f in ENERGY_FIELDS)} WHERE month=?",
        [round(max(0.0, (total[f] or 0.0) - finer[f]), 1) for f in ENERGY_FIELDS] + [month],
    )


def rest_rows(db: Database, first: str = "0000-01-01", last_excl: str = "9999-12-31") -> list[dict[str, Any]]:
    """The rests of the months that lie completely in [first, last_excl), like daily rows on the
    1st, marked with `rest`."""
    out = []
    for r in db.query("SELECT * FROM month_totals ORDER BY month"):
        start, end = month_days(r["month"])
        rest = {f: r[f"rest_{f}"] or 0.0 for f in ENERGY_FIELDS}
        if start >= first and end <= last_excl and any(rest.values()):
            out.append({"day": start, **rest, "pv_peak_w": None, "soc_min": None, "soc_max": None, "source": MONTH_TOTAL, "rest": True, "until": r["until"]})
    return out
