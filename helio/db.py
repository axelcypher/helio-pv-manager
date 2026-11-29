"""SQLite storage.

Why SQLite: one household, ~300 five-minute rows a day (about 25 MB a year with indexes),
no concurrent writers besides the app itself, and the operator backs up files under
/data/db with restic plus a consistent `.backup` dump. A time-series server would add a
container and operations for no gain at this size.

Resolution follows the Sunny Portal: live values in memory (every few seconds, last hours),
five-minute rows (`samples`), daily rows (`daily`); months, years and the total are sums
over `daily`.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator

SCHEMA_VERSION = 1

ENERGY_FIELDS = (
    "pv_wh",
    "load_wh",
    "import_wh",
    "export_wh",
    "bat_charge_wh",
    "bat_discharge_wh",
    "ev_wh",
    "ev_pv_wh",
    "ev_bat_wh",
)
POWER_FIELDS = ("pv_w", "load_w", "import_w", "export_w", "bat_charge_w", "bat_discharge_w", "ev_w")

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

-- five-minute rows; ts = start of the interval, unix seconds (UTC)
CREATE TABLE IF NOT EXISTS samples (
    ts INTEGER PRIMARY KEY,
    {", ".join(f"{f} REAL" for f in POWER_FIELDS)},
    soc REAL,
    {", ".join(f"{f} REAL NOT NULL DEFAULT 0" for f in ENERGY_FIELDS)},
    source TEXT NOT NULL DEFAULT 'live'
);
CREATE TABLE IF NOT EXISTS inverter_samples (
    ts INTEGER NOT NULL,
    device TEXT NOT NULL,
    power_w REAL,
    energy_wh REAL NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'live',
    PRIMARY KEY (ts, device)
);
-- per PV input (MPPT) of an inverter, input = "<device>:A" or "<device>:B"
CREATE TABLE IF NOT EXISTS input_samples (
    ts INTEGER NOT NULL,
    input TEXT NOT NULL,
    power_w REAL,
    energy_wh REAL NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'live',
    PRIMARY KEY (ts, input)
);

-- one row per local calendar day
CREATE TABLE IF NOT EXISTS daily (
    day TEXT PRIMARY KEY,
    {", ".join(f"{f} REAL NOT NULL DEFAULT 0" for f in ENERGY_FIELDS)},
    pv_peak_w REAL,
    soc_min REAL,
    soc_max REAL,
    source TEXT NOT NULL DEFAULT 'live'
);
CREATE TABLE IF NOT EXISTS inverter_daily (
    day TEXT NOT NULL,
    device TEXT NOT NULL,
    energy_wh REAL NOT NULL DEFAULT 0,
    peak_w REAL,
    source TEXT NOT NULL DEFAULT 'live',
    PRIMARY KEY (day, device)
);
CREATE TABLE IF NOT EXISTS input_daily (
    day TEXT NOT NULL,
    input TEXT NOT NULL,
    energy_wh REAL NOT NULL DEFAULT 0,
    peak_w REAL,
    source TEXT NOT NULL DEFAULT 'live',
    PRIMARY KEY (day, input)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    level TEXT NOT NULL,
    category TEXT NOT NULL,
    device TEXT,
    message TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'live'
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);

CREATE TABLE IF NOT EXISTS ev_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    start_ts INTEGER NOT NULL,
    end_ts INTEGER,
    energy_wh REAL NOT NULL DEFAULT 0,
    pv_wh REAL NOT NULL DEFAULT 0,
    bat_wh REAL NOT NULL DEFAULT 0,
    max_power_w REAL NOT NULL DEFAULT 0,
    mode TEXT,
    cost_eur REAL,
    source TEXT NOT NULL DEFAULT 'live'
);

-- day-ahead exchange price per interval start (unix seconds), EUR/MWh
CREATE TABLE IF NOT EXISTS prices (ts INTEGER PRIMARY KEY, eur_mwh REAL NOT NULL);

-- recording gaps filled from the device counters (gaps.py): start and end readings
CREATE TABLE IF NOT EXISTS gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    ts_from INTEGER NOT NULL,
    ts_to INTEGER NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    filled INTEGER NOT NULL DEFAULT 0,
    complete INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,
    rows INTEGER NOT NULL,
    first TEXT,
    last TEXT
);
"""


class Database:
    """A thin, thread-safe wrapper: one connection, serialised by a lock (the app is small)."""

    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA)
            current = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if current is None:
                self._conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            elif int(current[0]) > SCHEMA_VERSION:
                raise RuntimeError(
                    f"database schema {current[0]} is newer than this version ({SCHEMA_VERSION})"
                )

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params: Any = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def schema_version(self) -> int:
        row = self.one("SELECT value FROM meta WHERE key='schema_version'")
        return int(row["value"]) if row else 0

    def size_bytes(self) -> int:
        if self.path == ":memory:":
            return 0
        total = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                total += os.path.getsize(self.path + suffix)
            except OSError:
                pass
        return total

    def close(self) -> None:
        with self._lock:
            self._conn.close()
