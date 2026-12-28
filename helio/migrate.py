"""Move the SQLite database into Postgres, without losing a row.

    python -m helio.migrate --from /data/helio.db              # copy, then verify
    python -m helio.migrate --from /data/helio.db --verify-only

The target comes from HELIO_DATABASE_URL (or PG* variables, see db.database_url).

- The SQLite file is opened read-only and checked (PRAGMA integrity_check) first. Run it
  on a copy or a `.backup` dump while the old container is stopped, so nothing changes
  underneath; the file itself stays untouched as the backup.
- The copy refuses while a Helio replica is connected to the target (scale to 0 first),
  locks the target tables against writes, refuses a target that already holds data and fractions in integer columns
  (Postgres would round them), and runs as one transaction that is verified before the
  commit: either every table arrives unchanged or nothing does.
- Verification compares, per table, the row count, the sum of every numeric column and a
  SHA-256 over all rows in primary-key order (numbers compared by value, so 3 and 3.0
  match, 3.5 in an integer column does not). Exit code 0 only if every table matches.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
import sys
import time
from datetime import datetime
from typing import Any, Iterable
from urllib.parse import quote

from .db import PgDatabase, database_url

# order matters only for readability; there are no foreign keys
TABLES = (
    "meta", "settings", "samples", "inverter_samples", "input_samples", "daily", "inverter_daily",
    "input_daily", "events", "ev_sessions", "prices", "gaps", "imports", "channel_samples", "month_totals",
)
# transient cluster tables are not carried over
SKIP = {"runtime", "live_history", "commands", "leader_lease"}
BATCH = 2000


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _norm(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer() and abs(value) < 2**53:
            return int(value)
        return repr(value)
    return value


def _sqlite_pk(conn: sqlite3.Connection, table: str) -> list[str]:
    info = conn.execute(f"PRAGMA table_info({_q(table)})").fetchall()
    pk = [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5]]
    return pk or [r[1] for r in info]


def _sqlite_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({_q(table)})").fetchall()]


def _digest(rows: Iterable[Iterable[Any]]) -> tuple[int, str]:
    h = hashlib.sha256()
    n = 0
    for row in rows:
        h.update(json.dumps([_norm(v) for v in row], ensure_ascii=False, default=str).encode())
        h.update(b"\n")
        n += 1
    return n, h.hexdigest()


def _pg_rows(pg: PgDatabase, sql: str) -> Iterable[tuple]:
    from psycopg.rows import tuple_row

    with pg._conn() as conn:
        with conn.transaction():  # a savepoint inside copy()'s transaction
            with conn.cursor(name="helio_verify", row_factory=tuple_row) as cur:
                cur.itersize = BATCH
                cur.execute(sql)
                for row in cur:
                    yield tuple(row)


def open_sqlite(path: str) -> sqlite3.Connection:
    if not os.path.isfile(path):
        raise SystemExit(f"SQLite-Datei nicht gefunden: {path}")
    # immutable ignores a -wal/-journal file: transactions only in there would be missing from
    # the copy and from the check alike. Only a closed file or a .backup dump is accepted.
    for suffix in ("-wal", "-journal"):
        side = path + suffix
        if os.path.exists(side) and os.path.getsize(side) > 0:
            raise SystemExit(
                f"{side} ist nicht leer: die Datei ist nicht abgeschlossen. Bitte eine Kopie per "
                "sqlite3 .backup (db-dump) verwenden. Abbruch, nichts geändert."
            )
    # read-only and immutable: works on a read-only mount (NFS) and with a WAL-mode copy,
    # and nothing is ever written next to it
    conn = sqlite3.connect(f"file:{quote(os.path.abspath(path))}?mode=ro&immutable=1", uri=True)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.DatabaseError as exc:  # not a database at all, or unreadable
        conn.close()
        raise SystemExit(f"SQLite-Datei nicht lesbar: {exc}. Abbruch, nichts geändert.") from None
    if result != "ok":
        raise SystemExit(f"SQLite-Datei beschädigt: {result}")
    return conn


def tables_of(src: sqlite3.Connection) -> list[str]:
    present = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    unknown = present - set(TABLES) - SKIP
    if unknown:
        raise SystemExit(f"Unbekannte Tabellen in der SQLite-Datei: {', '.join(sorted(unknown))}")
    return [t for t in TABLES if t in present]


class Mismatch(Exception):
    def __init__(self, report: dict[str, Any]):
        super().__init__("Verifikation fehlgeschlagen")
        self.report = report


def _integer_columns(src: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in src.execute(f"PRAGMA table_info({_q(table)})").fetchall() if (r[2] or "").upper() == "INTEGER"]


def precheck(src: sqlite3.Connection) -> None:
    """SQLite lets a fraction sit in an INTEGER column; Postgres would round it. Refuse."""
    for table in tables_of(src):
        for col in _integer_columns(src, table):
            n = src.execute(
                f"SELECT COUNT(*) FROM {_q(table)} WHERE typeof({_q(col)}) = 'real' AND {_q(col)} <> CAST({_q(col)} AS INTEGER)"
            ).fetchone()[0]
            if n:
                raise SystemExit(f"{table}.{col}: {n} Werte mit Nachkommastellen in einer Ganzzahl-Spalte. Abbruch, nichts geändert.")
            bad = src.execute(f"SELECT COUNT(*) FROM {_q(table)} WHERE typeof({_q(col)}) = 'text'").fetchone()[0]
            if bad:
                raise SystemExit(f"{table}.{col}: {bad} Textwerte in einer Ganzzahl-Spalte. Abbruch, nichts geändert.")


def copy(src: sqlite3.Connection, pg: PgDatabase, replace: bool = False) -> dict[str, int]:
    """Copy and verify in one transaction: on any mismatch nothing is committed.

    replace: the target already holds data (a parallel run in the cluster before the switch):
    empty every Helio table first, in the same transaction, so on any error the old content
    stays. Without it a target with data is refused."""
    tables = tables_of(src)
    precheck(src)
    with pg.tx() as tx:
        conn = tx.raw
        # no running Helio may write into the target meanwhile: refuse while one is connected,
        # and block writes until the commit
        others = conn.execute(
            "SELECT COUNT(*) AS n FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() "
            "AND application_name LIKE 'helio%%' AND application_name <> current_setting('application_name')"
        ).fetchone()["n"]
        if others:
            raise SystemExit(f"{others} Helio-Verbindung(en) zur Ziel-Datenbank offen: erst alle Replikas auf 0 skalieren. Abbruch, nichts geändert.")
        conn.execute("SET LOCAL lock_timeout = '10s'")
        if replace:
            # every table of the app, also those the source lacks, and the cluster's own state
            # (hand-over entries, live history, queued commands): nothing of the parallel run may
            # be continued or merged into the copied data. The lease stays: its epoch only grows.
            present = {r["table_name"] for r in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()").fetchall()}
            wipe = [t for t in TABLES + ("runtime", "live_history", "commands") if t in present]
            conn.execute("TRUNCATE " + ", ".join(_q(t) for t in wipe) + " RESTART IDENTITY")
        else:
            conn.execute("LOCK TABLE " + ", ".join(_q(t) for t in tables) + " IN EXCLUSIVE MODE")
        conn.execute("SET LOCAL lock_timeout = 0")
        for table in tables:
            if table == "meta":
                n = conn.execute("SELECT COUNT(*) AS n FROM meta WHERE key <> 'schema_version'").fetchone()["n"]
            else:
                n = conn.execute(f"SELECT COUNT(*) AS n FROM {_q(table)}").fetchone()["n"]
            if n:
                raise SystemExit(f"Ziel nicht leer: {table} hat {n} Zeilen. Abbruch, nichts geändert.")
        # the schema row of a fresh target comes from the source
        conn.execute("DELETE FROM meta")
        counts = {}
        for table in tables:
            cols = _sqlite_columns(src, table)
            col_sql = ", ".join(_q(c) for c in cols)
            insert = f"INSERT INTO {_q(table)} ({col_sql}) VALUES ({', '.join(['%s'] * len(cols))})"
            cur = src.execute(f"SELECT {col_sql} FROM {_q(table)}")
            total = 0
            with conn.cursor() as pc:
                while True:
                    batch = cur.fetchmany(BATCH)
                    if not batch:
                        break
                    pc.executemany(insert, batch)
                    total += len(batch)
            counts[table] = total
            if "id" in cols:
                conn.execute(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), COALESCE(MAX(id), 1), MAX(id) IS NOT NULL) FROM {_q(table)}"
                )
        report = verify(src, pg)  # still inside the transaction
        if not report["ok"]:
            raise Mismatch(report)  # rolls everything back
        # the app starts leading on this database only with this mark (HELIO_REQUIRE_MIGRATION)
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('migrated', %s)",
            (json.dumps({"at": int(time.time()), "rows": counts}),),
        )
    return counts


def verify(src: sqlite3.Connection, pg: PgDatabase) -> dict[str, Any]:
    report: dict[str, Any] = {"tables": {}, "ok": True}
    for table in tables_of(src):
        cols = _sqlite_columns(src, table)
        pk = _sqlite_pk(src, table)
        col_sql = ", ".join(_q(c) for c in cols)
        text_cols = {r[1] for r in src.execute(f"PRAGMA table_info({_q(table)})").fetchall() if (r[2] or "").upper() == "TEXT"}
        order = ", ".join(_q(c) for c in pk)
        # byte order on both sides (SQLite BINARY = Postgres "C"), whatever the server locale
        pg_order = ", ".join(_q(c) + (' COLLATE "C"' if c in text_cols else "") for c in pk)
        # the migration's own mark is not part of the source
        where = " WHERE key <> 'migrated'" if table == "meta" else ""
        n_src, h_src = _digest(src.execute(f"SELECT {col_sql} FROM {_q(table)}{where} ORDER BY {order}"))
        n_pg, h_pg = _digest(_pg_rows(pg, f"SELECT {col_sql} FROM {_q(table)}{where} ORDER BY {pg_order}"))
        numeric = [
            r[1] for r in src.execute(f"PRAGMA table_info({_q(table)})").fetchall()
            if (r[2] or "").upper() in ("REAL", "INTEGER")
        ]
        sums: dict[str, Any] = {}
        sums_ok = True
        for c in numeric:
            a = src.execute(f"SELECT TOTAL({_q(c)}) FROM {_q(table)}").fetchone()[0] or 0.0
            b = pg.one(f"SELECT COALESCE(SUM({_q(c)}), 0)::float8 AS s FROM {_q(table)}")["s"] or 0.0
            same = math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-6)
            sums_ok &= same
            sums[c] = {"sqlite": round(float(a), 3), "postgres": round(float(b), 3), "ok": same}
        ok = n_src == n_pg and h_src == h_pg and sums_ok
        report["tables"][table] = {"rows_sqlite": n_src, "rows_postgres": n_pg, "sha256_match": h_src == h_pg, "sums": sums, "ok": ok}
        report["ok"] &= ok
    return report


def _parse_time(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        pass
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.timestamp()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m helio.migrate", description="SQLite → Postgres, mit Prüfung")
    ap.add_argument("--from", dest="source", required=True, help="Pfad zur SQLite-Datei (Kopie oder .backup-Dump)")
    ap.add_argument("--verify-only", action="store_true", help="nur vergleichen, nichts schreiben")
    ap.add_argument("--report", help="Bericht zusätzlich als JSON-Datei schreiben")
    ap.add_argument("--replace", action="store_true",
                    help="Ziel mit Daten (Parallelbetrieb) in derselben Transaktion leeren und neu befüllen")
    ap.add_argument("--not-before", help="Abbruch, wenn die Quelldatei älter ist (ISO-Zeit oder Unix-Sekunden), "
                    "z. B. der Stopp der alten Instanz")
    args = ap.parse_args(argv)
    if args.not_before:
        limit = _parse_time(args.not_before)
        if limit is None:
            print(f"--not-before nicht lesbar: {args.not_before}", file=sys.stderr)
            return 2
        mtime = os.path.getmtime(args.source)
        if mtime < limit:
            print(f"Quelle von {datetime.fromtimestamp(mtime).isoformat(timespec='seconds')} ist älter als "
                  f"--not-before {datetime.fromtimestamp(limit).isoformat(timespec='seconds')}: Abbruch, nichts geändert.",
                  file=sys.stderr)
            return 3
    url = database_url()
    if url is None:
        print("HELIO_DATABASE_URL (oder PGHOST …) fehlt", file=sys.stderr)
        return 2
    src = open_sqlite(args.source)
    # one long transaction: no idle/statement timeouts for the copy (the app's pool has them)
    pg = PgDatabase(url, application_name="helio-migrate",
                    options="-c statement_timeout=0 -c idle_in_transaction_session_timeout=0 -c lock_timeout=0")
    try:
        started = time.time()
        copied = None
        if not args.verify_only:
            try:
                copied = copy(src, pg, replace=args.replace)
            except Mismatch as exc:
                exc.report["copied"] = None
                exc.report["rolled_back"] = True
                print(json.dumps(exc.report, indent=2, ensure_ascii=False))
                print("VERIFIKATION FEHLGESCHLAGEN: nichts übernommen (Rollback)", file=sys.stderr)
                return 1
        report = verify(src, pg)
        report["copied"] = copied
        if copied is not None and not pg.one("SELECT 1 AS x FROM meta WHERE key LIKE 'last_point:%%'"):
            # without a restart point the first leader cannot estimate the switchover pause
            print("WARNUNG: kein Zählerstand-Startpunkt (meta.last_point) in der Quelle: die Pause "
                  "bis zum ersten Postgres-Leader wird nicht geschätzt (CSV-Import kann sie füllen)", file=sys.stderr)
        report["source"] = args.source
        report["seconds"] = round(time.time() - started, 1)
    finally:
        pg.close()
        src.close()
    text = json.dumps(report, indent=2, ensure_ascii=False)
    print(text)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            fh.write(text)
    print("VERIFIKATION OK" if report["ok"] else "VERIFIKATION FEHLGESCHLAGEN", file=sys.stderr)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
