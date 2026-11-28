from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

BUCKET = 300  # five minutes


def tz(name: str) -> ZoneInfo:
    return ZoneInfo(name)


def bucket_start(ts: float) -> int:
    return int(ts // BUCKET * BUCKET)


def local_day(ts: float, zone: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, zone).date().isoformat()


def day_bounds(day: str | date, zone: ZoneInfo) -> tuple[int, int]:
    d = date.fromisoformat(day) if isinstance(day, str) else day
    start = datetime.combine(d, dtime(0), zone)
    end = datetime.combine(d + timedelta(days=1), dtime(0), zone)
    return int(start.timestamp()), int(end.timestamp())
