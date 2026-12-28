import atexit
import itertools
import os
import sys

os.environ.setdefault("HELIO_FETCH_WEATHER", "false")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# HELIO_TEST_PG=postgresql://... runs the whole suite against Postgres: every
# Database(":memory:") becomes a fresh schema in that database, a file path always the same one.
PG_URL = os.environ.get("HELIO_TEST_PG", "").strip()

if PG_URL:
    import psycopg

    import helio.db as _db

    _counter = itertools.count()
    _schemas: list[str] = []
    _files: dict[str, str] = {}  # a path opened again is the same database
    _open: list = []

    def _pg_database(path: str = ":memory:"):
        name = _files.get(path)
        if name is None:
            name = f"t{os.getpid()}_{next(_counter)}"
            with psycopg.connect(PG_URL, autocommit=True) as conn:
                conn.execute(f"CREATE SCHEMA {name}")
            _schemas.append(name)
            if path != ":memory:":
                _files[path] = name
        db = _db.PgDatabase(PG_URL, min_size=1, max_size=3, options=f"-c search_path={name}", num_workers=1)
        _open.append(db)
        return db

    def _cleanup() -> None:
        for db in _open:
            try:
                db.close()
            except Exception:
                pass
        with psycopg.connect(PG_URL, autocommit=True) as conn:
            for name in _schemas:
                conn.execute(f"DROP SCHEMA IF EXISTS {name} CASCADE")

    atexit.register(_cleanup)
    _db.Database = _pg_database  # type: ignore[assignment]

    import pytest

    @pytest.fixture(autouse=True)
    def _close_pg_pools():
        """Each test's pools close after it, so the suite stays below max_connections."""
        yield
        while _open:
            try:
                _open.pop().close()
            except Exception:
                pass
