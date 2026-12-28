"""Storage: PostgreSQL (CloudNativePG) in the cluster, SQLite for a single container,
development and tests.

Both run the same SQL: the app writes SQLite-flavoured statements with `?` placeholders,
and the Postgres backend translates them (placeholders, INSERT OR IGNORE, GROUP_CONCAT).
With Postgres several replicas share one database; every multi-statement transaction
takes a cluster-wide advisory lock, so they stay serialised the way SQLite's single
writer serialised them. The leader election (cluster.py) uses its own connection.

Resolution follows the Sunny Portal: live values in memory (every few seconds, last hours),
five-minute rows (`samples`), daily rows (`daily`); months, years and the total are sums
over `daily` (plus the rest of imported monthly totals, `month_totals`).
"""

from __future__ import annotations

import os
import sqlite3
import re
import threading
from decimal import Decimal
from functools import lru_cache
from contextlib import contextmanager
from typing import Any, Iterator

from .secret_files import secret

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
-- imported monthly totals of months that also have finer values, and what of them is in no
-- day (rest_*); until = when the total was imported, unix seconds (months.py)
CREATE TABLE IF NOT EXISTS month_totals (
    month TEXT PRIMARY KEY,
    until INTEGER NOT NULL,
    {", ".join(f"{f} REAL NOT NULL DEFAULT 0" for f in ENERGY_FIELDS)},
    {", ".join(f"rest_{f} REAL NOT NULL DEFAULT 0" for f in ENERGY_FIELDS)}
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
    "end" TEXT NOT NULL,
    filled INTEGER NOT NULL DEFAULT 0,
    complete INTEGER NOT NULL DEFAULT 1
);

-- cluster: the leader publishes its live state for the other replicas (cluster.py)
CREATE TABLE IF NOT EXISTS runtime (key TEXT PRIMARY KEY, value TEXT NOT NULL, ts INTEGER NOT NULL);
-- live points of the last hours (ms since epoch), so a replica that becomes leader or
-- serves the UI has the same live history
CREATE TABLE IF NOT EXISTS live_history (ts INTEGER PRIMARY KEY, value TEXT NOT NULL);
-- actions only the leader may carry out (wallbox tests), queued by any replica
CREATE TABLE IF NOT EXISTS commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created INTEGER NOT NULL,
    claimed INTEGER,
    done INTEGER,
    result TEXT,
    error TEXT
);

-- leader epoch, written when a leadership begins (cluster.py)
CREATE TABLE IF NOT EXISTS leader_lease (id INTEGER PRIMARY KEY, holder TEXT NOT NULL, epoch INTEGER NOT NULL, renewed INTEGER NOT NULL);

-- five-minute means of device measurements for the free charts (analysis.py)
CREATE TABLE IF NOT EXISTS channel_samples (
    ts INTEGER NOT NULL,
    device TEXT NOT NULL,
    channel TEXT NOT NULL,
    value REAL,
    source TEXT NOT NULL DEFAULT 'live',
    PRIMARY KEY (device, channel, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS channel_samples_ts ON channel_samples (ts);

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

# idempotent upgrades of existing Postgres tables, applied on every start under the write lock
# (table, column, statement): run only when the column is missing, so a normal start takes
# no ACCESS EXCLUSIVE lock on a table the leader uses
PG_UPGRADES = (
    ("commands", "claimed", "ALTER TABLE commands ADD COLUMN IF NOT EXISTS claimed BIGINT"),
)

# advisory lock keys (two int4): "HELI" + purpose
LOCK_SPACE = 0x48454C49
LEADER_LOCK = (LOCK_SPACE, 1)
WRITE_LOCK = (LOCK_SPACE, 2)


def pg_schema(schema: str = SCHEMA) -> str:
    """The SQLite schema in Postgres types: REAL is a double in SQLite, so DOUBLE PRECISION
    (Postgres REAL is a 4-byte float and would round the stored values)."""
    out = re.sub(r"--[^\n]*", "", schema)
    out = out.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY")
    out = re.sub(r"\bINTEGER\b", "BIGINT", out)
    out = re.sub(r"\bREAL\b", "DOUBLE PRECISION", out)
    out = out.replace(") WITHOUT ROWID;", ");")  # SQLite only: no hidden rowid next to the key
    return out


# only the single-argument form over a plain expression (what the app uses)
_GROUP_CONCAT = re.compile(r"GROUP_CONCAT\(\s*(DISTINCT\s+)?([^(),]+?)\s*\)", re.IGNORECASE)
_UNSUPPORTED = re.compile(r"GROUP_CONCAT\s*\(|INSERT\s+OR\s+(REPLACE|ABORT|FAIL|ROLLBACK)\b|REPLACE\s+INTO", re.IGNORECASE)


@lru_cache(maxsize=1024)
def pg_sql(sql: str) -> str:
    """Translate one SQLite-flavoured statement to Postgres."""
    out = []
    quoted = False
    for ch in sql:
        if ch == "'":
            quoted = not quoted
            out.append(ch)
        elif ch == "?" and not quoted:
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
    text = "".join(out)
    text = _GROUP_CONCAT.sub(lambda m: f"string_agg({m.group(1) or ''}({m.group(2)})::text, ',')", text)
    if _UNSUPPORTED.search(text):
        raise ValueError(f"SQL nicht für Postgres übersetzbar: {sql}")
    if re.match(r"\s*INSERT\s+OR\s+IGNORE\s+INTO", text, re.IGNORECASE):
        text = re.sub(r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", text, count=1, flags=re.IGNORECASE)
        text = text.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    return text


def _pg_params(params: Any) -> Any:
    if isinstance(params, dict):
        return {k: int(v) if isinstance(v, bool) else v for k, v in params.items()}
    return tuple(int(v) if isinstance(v, bool) else v for v in params)


def _py(value: Any) -> Any:
    # SUM over BIGINT is NUMERIC in Postgres; SQLite hands back numbers
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() and abs(value) < 2**53 else float(value)
    return value


class Result:
    """What a cursor gives back, the same for both backends."""

    def __init__(self, rows: list[dict[str, Any]] | None, rowcount: int, lastrowid: int | None = None):
        self._rows = rows or []
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def fetchall(self) -> list[dict[str, Any]]:
        return self._rows

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)



class Database:
    """SQLite: one connection, serialised by a lock (the app is small)."""

    is_postgres = False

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
            self._migrate_sqlite()
            current = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if current is None:
                self._conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            elif int(current[0]) > SCHEMA_VERSION:
                raise RuntimeError(
                    f"database schema {current[0]} is newer than this version ({SCHEMA_VERSION})"
                )

    def _migrate_sqlite(self) -> None:
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(gaps)").fetchall()}
        if "complete" not in cols:
            self._conn.execute("ALTER TABLE gaps ADD COLUMN complete INTEGER NOT NULL DEFAULT 1")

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

    def insert(self, sql: str, params: Any = ()) -> int:
        """INSERT into a table with an id column; returns the new id."""
        with self._lock:
            return int(self._conn.execute(sql, params).lastrowid)

    def columns(self, table: str) -> set[str]:
        with self._lock:
            return {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params: Any = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def schema_version(self) -> int:
        row = self.one("SELECT value FROM meta WHERE key='schema_version'")
        return int(row["value"]) if row else 0

    def ping(self) -> bool:
        try:
            return self.one("SELECT 1 AS ok") is not None
        except Exception:  # noqa: BLE001 - health check
            return False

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


class _PgConn:
    """A connection inside a transaction, with the SQLite-style execute of the app."""

    def __init__(self, conn):
        self.raw = conn

    def execute(self, sql: str, params: Any = ()) -> Result:
        return _pg_execute(self.raw, sql, params)

    def executemany(self, sql: str, seq) -> Result:
        with self.raw.cursor() as cur:
            cur.executemany(pg_sql(sql), [_pg_params(p) for p in seq])
            return Result(None, cur.rowcount)


def _pg_execute(conn, sql: str, params: Any = (), returning: bool = False) -> Result:
    text = pg_sql(sql)
    if returning:
        text = text.rstrip().rstrip(";") + " RETURNING id"
    with conn.cursor() as cur:
        cur.execute(text, _pg_params(params))
        rows = None
        if cur.description is not None:
            rows = [{k: _py(v) for k, v in r.items()} for r in cur.fetchall()]
        lastrowid = rows[0]["id"] if returning and rows else None
        return Result(rows, cur.rowcount, lastrowid)


class StaleLeader(Exception):
    """A replaced leader tried to commit: its transaction was rolled back."""


class PgDatabase:
    """PostgreSQL (CloudNativePG). A small pool; statements outside tx() autocommit.

    Several replicas share the database. tx() takes a transaction-scoped advisory lock, so
    multi-statement writes (imports, gap fills, purges) never interleave between replicas.
    A tx() on a thread makes every statement of that thread use its connection, as the
    single SQLite connection did."""

    is_postgres = True

    def __init__(self, conninfo: str, *, min_size: int = 1, max_size: int = 10, application_name: str = "helio", options: str | None = None, num_workers: int = 2):
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        self.conninfo = conninfo
        self.path = "postgres"
        kwargs: dict[str, Any] = {
            "autocommit": True,
            "row_factory": dict_row,
            # no server-side prepared statements: works behind PgBouncer as well
            "prepare_threshold": None,
            "application_name": application_name,
            "connect_timeout": 5,
            "keepalives": 1,
            "keepalives_idle": 10,
            "keepalives_interval": 5,
            "keepalives_count": 3,
            # nothing may hang the event loop for long (a long import holds row locks and the
            # write lock): give up and retry on the next round instead
            "options": "-c lock_timeout=5s -c statement_timeout=30s -c idle_in_transaction_session_timeout=30s",
            # a stalled path to the database fails within seconds instead of hanging requests
            "tcp_user_timeout": 10000,
        }
        if options:
            kwargs["options"] = kwargs["options"] + " " + options
        self._local = threading.local()
        self.pool = ConnectionPool(
            conninfo, min_size=min_size, max_size=max_size, kwargs=kwargs, timeout=10,
            check=ConnectionPool.check_connection, open=False, name="helio", num_workers=num_workers,
        )
        self.pool.open(wait=True, timeout=30)
        with self.tx() as conn:
            indexes = {r["indexname"] for r in conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()").fetchall()}
            for statement in pg_schema().split(";"):
                if not statement.strip():
                    continue
                m = re.match(r"\s*CREATE INDEX IF NOT EXISTS (\w+)", statement)
                if m and m.group(1) in indexes:
                    continue  # even IF NOT EXISTS takes a ShareLock on the table
                conn.execute(statement)
            # columns added after a table first shipped (CREATE TABLE IF NOT EXISTS keeps old tables)
            for table, column, statement in PG_UPGRADES:
                present = conn.execute(
                    "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = ? AND column_name = ?",
                    (table, column),
                ).fetchone()
                if not present:
                    conn.execute(statement)
            row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row is None:
                conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            elif int(row["value"]) > SCHEMA_VERSION:
                raise RuntimeError(f"database schema {row['value']} is newer than this version ({SCHEMA_VERSION})")

    @contextmanager
    def _conn(self):
        current = getattr(self._local, "conn", None)
        if current is not None:
            if getattr(self._local, "savepoints", False):
                # inside a leader_tx: a failing statement (caught by the caller, as before
                # with autocommit) must not abort the whole transaction
                with current.transaction():
                    yield current
            else:
                yield current
            return
        with self.pool.connection() as conn:
            yield conn

    @contextmanager
    def tx(self) -> Iterator[_PgConn]:
        current = getattr(self._local, "conn", None)
        if current is not None:
            # inside a leader_tx (or another tx on this thread): a savepoint, same lock
            with current.transaction():
                current.execute("SELECT pg_advisory_xact_lock(%s::int, %s::int)", WRITE_LOCK)
                yield _PgConn(current)
            return
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(%s::int, %s::int)", WRITE_LOCK)
                self._local.conn = conn
                try:
                    yield _PgConn(conn)
                finally:
                    self._local.conn = None

    @contextmanager
    def leader_tx(self, epoch: int, holder: str | None = None) -> Iterator[None]:
        """All statements of this thread in one transaction that commits only while the
        lease still carries `epoch`: a leader replaced meanwhile (its successor raised the
        epoch) commits nothing, however late its work finishes."""
        if getattr(self._local, "conn", None) is not None:
            raise RuntimeError("nested transaction")
        with self.pool.connection() as conn:
            with conn.transaction():
                # a follower's import may hold the write lock for a while: wait for it rather
                # than roll back the round (this runs in a worker thread)
                conn.execute("SET LOCAL lock_timeout = '25s'")
                self._local.conn = conn
                self._local.savepoints = True
                try:
                    yield
                    # the last statement, with a row lock: a successor's epoch bump waits for
                    # this commit instead of slipping in between check and commit
                    row = conn.execute("SELECT epoch, holder FROM leader_lease WHERE id = 1 FOR SHARE").fetchone()
                    current = (row["epoch"], row["holder"]) if row else (None, None)
                    # the holder too: after a failover that lost the last bump, an epoch number
                    # can be handed out again, a pod name cannot
                    if current[0] != epoch or (holder is not None and current[1] != holder):
                        raise StaleLeader(f"Epoche {epoch} ({holder}) abgelöst durch {current[0]} ({current[1]})")
                finally:
                    self._local.conn = None
                    self._local.savepoints = False

    def execute(self, sql: str, params: Any = ()) -> Result:
        with self._conn() as conn:
            return _pg_execute(conn, sql, params)

    def insert(self, sql: str, params: Any = ()) -> int:
        with self._conn() as conn:
            new_id = _pg_execute(conn, sql, params, returning=True).lastrowid
        if new_id is None:
            raise RuntimeError("INSERT ohne neue Zeile")
        return int(new_id)

    def columns(self, table: str) -> set[str]:
        rows = self.query(
            "SELECT column_name AS name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = ?",
            (table,),
        )
        return {r["name"] for r in rows}

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        return self.execute(sql, params).fetchall()

    def one(self, sql: str, params: Any = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def schema_version(self) -> int:
        row = self.one("SELECT value FROM meta WHERE key='schema_version'")
        return int(row["value"]) if row else 0

    def ping(self) -> bool:
        try:
            return self.one("SELECT 1 AS ok") is not None
        except Exception:  # noqa: BLE001 - health check
            return False

    def size_bytes(self) -> int:
        row = self.one("SELECT pg_database_size(current_database()) AS n")
        return int(row["n"]) if row else 0

    def close(self) -> None:
        self.pool.close()


def database_url() -> str | None:
    """HELIO_DATABASE_URL (or a file named by HELIO_DATABASE_URL_FILE); without it but with
    PGHOST set, libpq takes everything from the PG* variables (the CloudNativePG app secret
    has host, port, dbname, user and password). PGPASSWORD may also come as a file
    (PGPASSWORD_FILE, see secret_files.py); libpq itself does not read that one."""
    url = secret("HELIO_DATABASE_URL").strip()
    if url:
        return url
    if os.environ.get("PGHOST"):
        password = secret("PGPASSWORD")
        if password and not os.environ.get("PGPASSWORD", "").strip():
            from psycopg.conninfo import make_conninfo

            return make_conninfo("", password=password)
        return ""
    return None


def open_database(sqlite_path: str, application_name: str = "helio"):
    url = database_url()
    if url is None:
        return Database(sqlite_path)
    return PgDatabase(url, application_name=application_name)
