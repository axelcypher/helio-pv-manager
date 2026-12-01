"""Several replicas, one leader.

Every replica serves the web UI and the API. Exactly one, the leader, polls the devices,
books energy, runs the charging control and writes to the wallbox and the battery.

Leader election: a Postgres advisory lock on a dedicated connection to the primary. The
lock lives as long as that session: when the pod dies, its network breaks or CloudNativePG
fails over, Postgres drops the session and the lock, and another replica takes over within
a few seconds. The session sets idle_session_timeout, so even a half-open connection (no
FIN, no RST) ends on the server after SESSION_TIMEOUT.

Fencing: before every Modbus write the leader proves, with a round trip over that very
connection, that it still holds the lock (modbus.set_write_guard). A leader that cannot
prove it within FENCE_TIMEOUT, or whose last good check is older than FENCE_WINDOW, steps
down at once and writes nothing more. FENCE_WINDOW is shorter than SESSION_TIMEOUT, so a
cut-off leader has stopped before Postgres can grant the lock to anyone else.

Takeover: a new leader neither books nor writes for TAKEOVER_GRACE after it got the lock.
The old leader may still have a write on the wire that passed its fence just before the
lock went away (a Modbus write with retries takes up to about 6 s), and it stops booking at
most FENCE_WINDOW after its last good check; the grace covers both. The pause is bridged
by the recording (energy.Accumulator).

Without Postgres (SQLite, one container) the single process is always the leader.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
from typing import Any, Awaitable, Callable

from .db import LEADER_LOCK

log = logging.getLogger("helio.cluster")

CHECK_INTERVAL = 2.0  # seconds between lock checks (and tries while following)
FENCE_TIMEOUT = 2.0  # one lock check may take this long
FENCE_WINDOW = 8.0  # without a good check for this long the leader steps down
FRESH_PROOF = 3.0  # a device write starts at most this long after the last lock proof
# the old leader's last write: its proof was checked on the server up to FENCE_TIMEOUT before
# the reply, the write starts within FRESH_PROOF and ends within modbus.WRITE_DEADLINE (4 s):
# 9 s after the last server-side proof at most; the lock cannot move before that proof
TAKEOVER_GRACE = FENCE_TIMEOUT + FRESH_PROOF + 4.0 + 3.0  # 12 s, 3 s margin  # a new leader waits this long before booking or writing
# after handing the role on (no device data), this replica waits before trying again, so another
# one (trying every CHECK_INTERVAL) gets the lock first
HAND_OFF = 3 * CHECK_INTERVAL
SESSION_TIMEOUT_S = 15  # idle_session_timeout of the lock session on the server
COMMAND_MAX_AGE = 30  # commands older than this are not carried out any more
HISTORY_SECONDS = 6 * 3600


class NotLeader(Exception):
    pass


def identity() -> str:
    return os.environ.get("POD_NAME") or os.environ.get("HOSTNAME") or socket.gethostname()


class SoloLeader:
    """One process, no Postgres: always the leader."""

    clustered = False

    def __init__(self) -> None:
        self.identity = identity()
        self.leading = True
        self.since = time.time()

    async def run(self, on_elected: Callable[[], Awaitable[None]], on_lost: Callable[[], Awaitable[None]]) -> None:
        await on_elected()

    async def fence(self) -> None:
        return None

    async def shutdown(self, graceful: Callable[[], Awaitable[None]]) -> None:
        try:
            await graceful()
        finally:
            await self.resign()

    async def resign(self) -> None:
        self.leading = False

    def info(self) -> dict[str, Any]:
        return {"clustered": False, "identity": self.identity, "leading": self.leading, "since": self.since}


class LeaderElection:
    clustered = True

    def __init__(self, conninfo: str, db=None) -> None:
        self.conninfo = conninfo
        self.db = db
        self.identity = identity()
        self.leading = False
        self.since: float | None = None
        self.last_ok = 0.0  # monotonic time of the last proven lock
        self.epoch: int | None = None
        self.uncertain = False
        self._lost_task: asyncio.Task | None = None
        self._hold_off_until = 0.0
        self._conn = None
        self._lock = asyncio.Lock()
        self._stop = False
        self.elected_mono = 0.0
        # device writes also need a streaming synchronous standby (see _sync_standby)
        self.require_sync_standby = os.environ.get("HELIO_FENCE_SYNC_STANDBY", "").lower() in {"1", "true", "yes"}
        # held while a leadership starts and while the app shuts down: once shutdown holds
        # it with _stop set, no new leadership can begin (see shutdown)
        self._transition = asyncio.Lock()
        self._on_lost: Callable[[], Awaitable[None]] | None = None

    async def _connect(self):
        import psycopg

        conn = await psycopg.AsyncConnection.connect(
            self.conninfo,
            autocommit=True,
            application_name=f"helio-leader:{self.identity}"[:63],
            connect_timeout=5,
            keepalives=1,
            keepalives_idle=3,
            keepalives_interval=2,
            keepalives_count=2,
            tcp_user_timeout=int(FENCE_WINDOW * 1000),
            prepare_threshold=None,
        )
        # server side: end the session (and the lock) on its own when this pod goes silent,
        # idle or in the middle of a reply
        for setting in (
            f"idle_session_timeout = '{SESSION_TIMEOUT_S}s'",
            "statement_timeout = '5s'",
            "lock_timeout = '2s'",
            "tcp_keepalives_idle = 5",
            "tcp_keepalives_interval = 2",
            "tcp_keepalives_count = 3",
            f"tcp_user_timeout = {SESSION_TIMEOUT_S * 1000 - 3000}",
            "client_connection_check_interval = '2s'",
            # lease renewals must not wait for the synchronous standby: a standby restart or
            # drain would otherwise demote the leader and stop the recording until CNPG drops
            # it. Device writes check the standby on their own (_sync_standby).
            "synchronous_commit = local",
        ):
            await conn.execute(f"SET {setting}")
        return conn

    async def _close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await conn.close()
            except Exception:  # noqa: BLE001
                pass

    async def _try_acquire(self) -> bool:
        if self._conn is None or self._conn.closed:
            await self._close()
            self._conn = await asyncio.wait_for(self._connect(), timeout=8)
        cur = await asyncio.wait_for(self._conn.execute("SELECT pg_try_advisory_lock(%s::int, %s::int)", LEADER_LOCK), timeout=FENCE_TIMEOUT)
        row = await cur.fetchone()
        if not (row and row[0]):
            return False
        # a new epoch for every leadership (checked read-only by _holds)
        cur = await asyncio.wait_for(
            self._conn.execute(
                "INSERT INTO leader_lease (id, holder, epoch, renewed) VALUES (1, %s, 1, %s) "
                "ON CONFLICT (id) DO UPDATE SET holder = excluded.holder, epoch = leader_lease.epoch + 1, renewed = excluded.renewed "
                "RETURNING epoch",
                (self.identity, int(time.time())),
            ),
            timeout=FENCE_TIMEOUT,
        )
        self.epoch = (await cur.fetchone())[0]
        return True

    async def _holds(self) -> bool:
        """Round trip over the lock session: this backend still holds the lock, and the lease
        row still carries this leader's epoch. Committed locally (synchronous_commit=local),
        so a stalled standby does not demote the leader; against an isolated old primary the
        device writes have their own check (_sync_standby, HELIO_FENCE_SYNC_STANDBY)."""
        if self._conn is None or self._conn.closed:
            return False
        # read-only: a leader transaction holds the lease row FOR SHARE until its commit (which
        # may wait for the synchronous standby); an UPDATE here would queue behind it and turn
        # a slow commit into a step-down
        cur = await asyncio.wait_for(
            self._conn.execute(
                "SELECT epoch FROM leader_lease WHERE id = 1 AND holder = %s AND epoch = %s "
                "AND EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
                "AND classid = %s::int::oid AND objid = %s::int::oid AND objsubid = 2 AND granted)",
                (self.identity, self.epoch, *LEADER_LOCK),
            ),
            timeout=FENCE_TIMEOUT,
        )
        row = await cur.fetchone()
        return bool(row)

    async def check(self) -> bool:
        async with self._lock:
            self.uncertain = False
            try:
                ok = await self._holds()
            except Exception as exc:  # noqa: BLE001 - any doubt means: not the leader
                log.warning("Leader-Prüfung fehlgeschlagen: %s", exc)
                ok = False
                # only a slow answer on a live session leaves room for doubt; a broken
                # session means the lock is gone
                import psycopg.errors as pgerr

                slow = (asyncio.TimeoutError, TimeoutError, pgerr.LockNotAvailable, pgerr.QueryCanceled)
                self.uncertain = isinstance(exc, slow) and self._conn is not None and not self._conn.closed
                if self.uncertain:
                    # the abandoned query may still run: cancel it, so the next check finds
                    # the session idle instead of failing on a busy connection
                    try:
                        await asyncio.wait_for(self._conn.cancel_safe(), timeout=FENCE_TIMEOUT)
                    except Exception:  # noqa: BLE001
                        self.uncertain = False
            if ok:
                self.last_ok = time.monotonic()
            return ok

    async def fence(self) -> None:
        """Called before every device write."""
        if not self.leading or time.monotonic() - self.last_ok > FENCE_WINDOW:
            raise NotLeader("nicht Leader: kein Schreibzugriff")
        if time.monotonic() - self.elected_mono < TAKEOVER_GRACE:
            raise NotLeader("Übernahme läuft: noch kein Schreibzugriff")
        if not await self.check():
            # a slow answer on a live session refuses this write only; the run loop decides
            # about stepping down with its grace (one slow commit must not cost the role)
            if not self.uncertain or time.monotonic() - self.last_ok > FENCE_WINDOW / 2:
                await self._step_down("Lock bei Schreibprüfung nicht bestätigt")
            raise NotLeader("Leader-Lock nicht bestätigt: kein Schreibzugriff")
        if self.require_sync_standby and not await self._sync_standby():
            raise NotLeader("kein synchroner Standby: kein Schreibzugriff")
        # the write follows right away: refuse if the proof is no longer fresh (the write
        # itself may take ~6 s, all of it must end well inside a successor's TAKEOVER_GRACE)
        if time.monotonic() - self.last_ok > FRESH_PROOF:
            raise NotLeader("Leader-Nachweis zu alt: kein Schreibzugriff")

    async def _sync_standby(self) -> bool:
        """Device writes only while this primary has a streaming synchronous standby: an old
        primary cut off from the cluster loses its standby when that one is promoted, so its
        leader cannot write even if its own session still works (split brain). Needs
        pg_read_all_stats for the role (pg_stat_replication)."""
        try:
            async with self._lock:
                if self._conn is None or self._conn.closed:
                    return False
                cur = await asyncio.wait_for(
                    self._conn.execute(
                        "SELECT NOT pg_is_in_recovery() AND EXISTS (SELECT 1 FROM pg_stat_replication "
                        "WHERE state = 'streaming' AND sync_state IN ('sync', 'quorum') "
                        "AND reply_time > now() - interval '5 seconds')"
                    ),
                    timeout=FENCE_TIMEOUT,
                )
                row = await cur.fetchone()
                return bool(row and row[0])
        except Exception as exc:  # noqa: BLE001 - no proof, no write
            log.warning("Prüfung des synchronen Standbys fehlgeschlagen: %s", exc)
            return False

    async def _step_down(self, reason: str, hold_off: float = 0.0) -> None:
        if not self.leading:
            return
        self._hold_off_until = time.monotonic() + hold_off
        self.leading = False
        self.since = None
        log.error("Leader abgegeben (%s)", reason)
        await self._close()  # ends the session: the lock is gone for sure
        if self._on_lost is not None:
            # its own task: the caller may be a fenced write inside the poll loop, which
            # on_lost stops
            self._lost_task = asyncio.create_task(self._run_lost(), name="leader-lost")

    async def _run_lost(self) -> None:
        try:
            await self._on_lost()
        except Exception:  # noqa: BLE001
            log.exception("Abgabe der Leader-Rolle fehlgeschlagen")

    async def run(self, on_elected: Callable[[], Awaitable[None]], on_lost: Callable[[], Awaitable[None]]) -> None:
        self._on_lost = on_lost
        while not self._stop:
            try:
                if self._lost_task is not None and not self._lost_task.done():
                    await self._lost_task
                if not self.leading and time.monotonic() < self._hold_off_until:
                    pass  # handed on: let another replica take the lock first
                elif not self.leading:
                    async with self._transition:
                        if self._stop:
                            break
                        async with self._lock:
                            got = await self._try_acquire()
                        if got:
                            self.leading = True
                            self.since = time.time()
                            self.last_ok = self.elected_mono = time.monotonic()
                            log.info("Leader: %s", self.identity)
                            await asyncio.to_thread(self._record)
                            try:
                                await on_elected()
                            except Exception:
                                log.exception("Start als Leader fehlgeschlagen")
                                await self._step_down("Start fehlgeschlagen")
                else:
                    # lost for sure (lock or lease gone, session broken): at once;
                    # only a timeout gets a few seconds of grace (writes stay fenced meanwhile)
                    if not await self.check() and (not self.uncertain or time.monotonic() - self.last_ok > FENCE_WINDOW / 2):
                        await self._step_down("Lock nicht bestätigt")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("Leaderwahl: %s", exc)
                await self._close()
                if self.leading:
                    await self._step_down(str(exc))
            await asyncio.sleep(CHECK_INTERVAL)

    def _record(self) -> None:
        if self.db is None:
            return
        try:
            self.db.execute(
                "INSERT INTO meta (key, value) VALUES ('leader', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps({"identity": self.identity, "since": self.since}),),
            )
        except Exception:  # noqa: BLE001 - informational only
            log.warning("Leader-Eintrag nicht gespeichert")

    async def shutdown(self, graceful: Callable[[], Awaitable[None]]) -> None:
        """Graceful end (SIGTERM): no new leadership from here on, a step-down in progress
        finishes, `graceful` runs (restore the devices while still fenced, hand over), then
        the lock is released."""
        async with self._transition:
            self._stop = True
        if self._lost_task is not None and not self._lost_task.done():
            await self._lost_task
        try:
            await graceful()
        finally:
            # graceful() may have lost the lock (a fenced write during the restore): that
            # step-down finishes before the app closes the database under it
            if self._lost_task is not None and not self._lost_task.done():
                await self._lost_task
            await self.resign()

    async def resign(self) -> None:
        """Release the lock; the caller has already restored the devices."""
        self._stop = True
        self.leading = False
        async with self._lock:
            if self._conn is not None and not self._conn.closed:
                try:
                    await asyncio.wait_for(self._conn.execute("SELECT pg_advisory_unlock(%s::int, %s::int)", LEADER_LOCK), timeout=FENCE_TIMEOUT)
                except Exception:  # noqa: BLE001 - closing the session releases it as well
                    pass
            await self._close()

    def proven(self) -> bool:
        """Leader with a lock check that succeeded within the fence window."""
        return self.leading and time.monotonic() - self.last_ok <= FENCE_WINDOW

    def info(self) -> dict[str, Any]:
        return {"clustered": True, "identity": self.identity, "leading": self.leading, "since": self.since}


def make_leader(db) -> SoloLeader | LeaderElection:
    if getattr(db, "is_postgres", False):
        return LeaderElection(db.conninfo, db)
    return SoloLeader()


# --- commands: actions that only the leader may carry out ---------------------------------
def queue_command(db, kind: str, payload: dict[str, Any]) -> int:
    return db.insert(
        "INSERT INTO commands (kind, payload, created) VALUES (?, ?, ?)", (kind, json.dumps(payload), int(time.time()))
    )


async def wait_command(db, command_id: int, timeout: float = TAKEOVER_GRACE + 5.0) -> dict[str, Any]:
    """Result of a queued command: {"result": ...} or {"error": ...}; None on timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        # off the event loop: a slow database must not stall this replica
        row = await asyncio.to_thread(db.one, "SELECT done, result, error FROM commands WHERE id=?", (command_id,))
        if row and row["done"]:
            return {"result": json.loads(row["result"]) if row["result"] else None, "error": row["error"]}
        await asyncio.sleep(0.25)
    # not taken: mark it so a leader appearing later does not run a stale action
    taken = (await asyncio.to_thread(
        db.execute, "UPDATE commands SET done=?, error=? WHERE id=? AND done IS NULL AND claimed IS NULL", (int(time.time()), "timeout", command_id)
    )).rowcount == 0
    if taken:
        row = await asyncio.to_thread(db.one, "SELECT done, result, error FROM commands WHERE id=?", (command_id,))
        if row and row["done"]:
            return {"result": json.loads(row["result"]) if row["result"] else None, "error": row["error"]}
        return {"result": None, "error": "Der Auftrag läuft noch auf der steuernden Instanz, Stand bitte gleich neu laden"}
    return {"result": None, "error": "Keine Instanz hat die Steuerung übernommen (Zeitüberschreitung)"}


def take_commands(db) -> list[dict[str, Any]]:
    """Claim the pending commands atomically: each runs once, even across a takeover."""
    now = int(time.time())
    db.execute("UPDATE commands SET done=?, error='expired' WHERE done IS NULL AND claimed IS NULL AND created < ?", (now, now - COMMAND_MAX_AGE))
    db.execute("DELETE FROM commands WHERE (done IS NOT NULL AND done < ?) OR created < ?", (now - 86400, now - 86400))
    rows = db.query(
        "UPDATE commands SET claimed=? WHERE id IN (SELECT id FROM commands WHERE done IS NULL AND claimed IS NULL "
        "ORDER BY id FOR UPDATE SKIP LOCKED) RETURNING id, kind, payload",
        (now,),
    )
    return [{"id": r["id"], "kind": r["kind"], "payload": json.loads(r["payload"])} for r in sorted(rows, key=lambda r: r["id"])]


def finish_command(db, command_id: int, result: Any = None, error: str | None = None) -> None:
    db.execute(
        "UPDATE commands SET done=?, result=?, error=? WHERE id=? AND done IS NULL",
        (int(time.time()), json.dumps(result) if result is not None else None, error, command_id),
    )
