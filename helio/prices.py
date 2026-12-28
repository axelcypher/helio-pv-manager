"""Day-ahead exchange prices from energy-charts.info (Fraunhofer ISE), no API key.

Used as the default household price until a fixed price is entered:
    price = (exchange price + surcharges) * (1 + VAT)
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .db import Database

log = logging.getLogger(__name__)


def parse_price_response(data: dict[str, Any]) -> list[tuple[int, float]]:
    """Accepts the v2 envelope ({data: [{timestamp, values: {...}}]}) and the v1 columnar
    form ({unix_seconds: [...], price: [...]})."""
    out: list[tuple[int, float]] = []
    if "unix_seconds" in data and "price" in data:
        for ts, price in zip(data["unix_seconds"], data["price"]):
            if price is not None:
                out.append((int(ts), float(price)))
        return out
    for row in data.get("data", []) or []:
        values = row.get("values") or {}
        price = next((v for v in values.values() if isinstance(v, (int, float))), None)
        stamp = row.get("timestamp")
        if price is None or stamp is None:
            continue
        ts = int(datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()) if not isinstance(stamp, (int, float)) else int(stamp)
        out.append((ts, float(price)))
    return out


async def fetch_prices(db: Database, url: str, zone: ZoneInfo, days_back: int = 1) -> int:
    today = datetime.now(zone).date()
    params = {"bzn": "DE-LU", "start": (today - timedelta(days=days_back)).isoformat(), "end": (today + timedelta(days=1)).isoformat()}
    async with httpx.AsyncClient(timeout=20, headers={"User-Agent": "helio/0.1"}) as client:
        r = await client.get(url, params=params)
        r.raise_for_status()
        rows = parse_price_response(r.json())
    await asyncio.to_thread(store_prices, db, rows)  # off the event loop
    return len(rows)


def days_without_prices(db: Database, zone: ZoneInfo, now: float, days: int = 30) -> int:
    """How many days back the oldest five-minute row without a price lies (at most `days`)."""
    row = db.one(
        "SELECT MIN(s.ts) AS ts FROM samples s WHERE s.ts >= ? AND s.ts <= ? "
        "AND NOT EXISTS (SELECT 1 FROM prices p WHERE p.ts > s.ts - 3600 AND p.ts <= s.ts)",
        (int(now) - days * 86400, int(now)),
    )
    if not row or row["ts"] is None:
        return 0
    return (datetime.fromtimestamp(now, zone).date() - datetime.fromtimestamp(row["ts"], zone).date()).days


def store_prices(db: Database, rows: list[tuple[int, float]]) -> None:
    with db.tx() as conn:
        conn.executemany(
            "INSERT INTO prices (ts, eur_mwh) VALUES (?, ?) ON CONFLICT(ts) DO UPDATE SET eur_mwh=excluded.eur_mwh", rows
        )


def household_ct(eur_mwh: float | None, tariff: dict[str, Any]) -> float:
    """ct/kWh paid for grid power."""
    if tariff["import_mode"] == "fixed" or eur_mwh is None:
        return float(tariff["import_ct"])
    spot_ct = eur_mwh / 10.0
    return (spot_ct + float(tariff["dynamic_surcharge_ct"])) * (1 + float(tariff["vat_percent"]) / 100)
