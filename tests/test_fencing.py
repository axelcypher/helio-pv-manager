"""Never two replicas at the devices: real leader elections against a small lock server, while the
network is slow, cut or the database fails over. All of it runs on a clock that jumps from one
timer to the next, so nothing waits and nothing depends on the speed of the machine."""

import asyncio
import random
import selectors
from types import SimpleNamespace

import pytest

from helio import cluster
from helio.cluster import FENCE_TIMEOUT, FENCE_WINDOW, FRESH_PROOF, HAND_OFF, SESSION_TIMEOUT_S, TAKEOVER_GRACE, LeaderElection, NotLeader
from helio.modbus import WRITE_DEADLINE


class Clock(selectors.SelectSelector):
    """Where the event loop would wait for its next timer, the time jumps there."""

    now = 0.0

    def select(self, timeout=None):
        assert timeout is not None, "nothing left that could happen"
        self.now += timeout
        return super().select(0)


class Loop(asyncio.SelectorEventLoop):
    def __init__(self, clock):
        super().__init__(clock)
        self.clock = clock

    def time(self):
        return self.clock.now

    def run_in_executor(self, executor, func, *args):
        done = self.create_future()  # no threads: they do not live on this clock
        done.set_result(func(*args))
        return done


class LockServer:
    """The database as the replicas see it: a lock that belongs to a session, and the lease row."""

    def __init__(self, clock):
        self.clock, self.holder, self.lease = clock, None, None
        self.standby, self.hangs = True, False
        self.sessions = []

    def end(self, session):
        session.alive = False
        if self.holder is session:
            self.holder = None

    def failover(self):
        for session in self.sessions:
            self.end(session)

    def answer(self, session, sql, params):
        for s in self.sessions:
            if s.alive and self.clock.now - s.heard > SESSION_TIMEOUT_S:
                self.end(s)
        if not session.alive:
            session.closed = True
            raise ConnectionError("terminating connection")
        session.heard = self.clock.now
        if "pg_try_advisory_lock" in sql:
            self.holder = self.holder or session
            return (self.holder is session,)
        if "pg_advisory_unlock" in sql:
            self.holder = None if self.holder is session else self.holder
            return (True,)
        if sql.startswith("INSERT INTO leader_lease"):
            self.lease = (params[0], (self.lease or ("", 0))[1] + 1)
            return (self.lease[1],)
        if sql.startswith("SELECT epoch FROM leader_lease"):
            return (params[1],) if self.lease == tuple(params[:2]) and self.holder is session else None
        assert "pg_stat_replication" in sql
        return (self.standby,)


class Session:
    """The part of psycopg.AsyncConnection that the election uses."""

    def __init__(self, server, link):
        self.server, self.link = server, link
        self.alive, self.closed, self.heard = True, False, server.clock.now
        server.sessions.append(self)

    async def execute(self, sql, params=()):
        if self.closed:
            raise ConnectionError("the connection is closed")
        await self.link.travel()
        while self.server.hangs:
            await asyncio.sleep(1)
        row = self.server.answer(self, sql, params)
        await self.link.travel()

        async def fetchone():
            return row

        return SimpleNamespace(fetchone=fetchone)

    async def cancel_safe(self):
        await self.link.travel()

    async def close(self):
        self.closed = True
        if not self.link.cut():  # a cut-off server only notices by its own timeout
            self.server.end(self)


class Link:
    """The way between one replica and the database."""

    def __init__(self, clock, delay=lambda: 0.01):
        self.clock, self.delay, self.cut_until = clock, delay, 0.0

    def cut(self):
        return self.clock.now < self.cut_until

    async def travel(self):
        await asyncio.sleep(self.delay())
        while self.cut():
            await asyncio.sleep(self.cut_until - self.clock.now)


class Replica:
    """A pod: its election loop, and a control that wants to write all the time."""

    def __init__(self, name, server, writes, rng, delay=lambda: 0.01):
        self.name, self.writes, self.rng, self.clock = name, writes, rng, server.clock
        self.link = Link(server.clock, delay)
        self.election = LeaderElection("")
        self.election.identity = name
        self.elected = self.lost = 0

        async def connect():
            await self.link.travel()
            return Session(server, self.link)

        self.election._connect = connect

    async def write(self):
        await self.election.fence()
        # the write goes out now and is over after WRITE_DEADLINE at the latest
        self.writes.append((self.clock.now, self.name))

    async def _elected(self):
        self.elected += 1
        await asyncio.sleep(self.rng.uniform(0, 3))

    async def _lost(self):
        self.lost += 1
        await asyncio.sleep(self.rng.uniform(0, 3))

    async def _control(self):
        while True:
            await asyncio.sleep(self.rng.uniform(0.1, 1.5))
            try:
                await self.write()
            except NotLeader:
                pass

    def start(self):
        self.tasks = [asyncio.create_task(self.election.run(self._elected, self._lost)), asyncio.create_task(self._control())]

    async def kill(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


@pytest.fixture
def world(monkeypatch):
    """run(scenario): scenario(server, clock) on the jumping clock, which the election uses too."""
    clock = Clock()
    monkeypatch.setattr(cluster, "time", SimpleNamespace(monotonic=lambda: 1000 + clock.now, time=lambda: 1_800_000_000 + clock.now))
    monkeypatch.delenv("HELIO_FENCE_SYNC_STANDBY", raising=False)
    with asyncio.Runner(loop_factory=lambda: Loop(clock)) as runner:
        yield lambda scenario: runner.run(scenario(LockServer(clock), clock))


def handovers(writes):
    """Between the last write of one replica and the first of another lies a whole write."""
    count = 0
    for (before, old), (after, new) in zip(writes, writes[1:]):
        if old != new:
            count += 1
            assert after - before >= WRITE_DEADLINE, f"{old} wrote at {before:.1f} s, {new} at {after:.1f} s"
    return count


@pytest.mark.parametrize("seed", range(6))
def test_two_replicas_never_write_at_the_same_time(world, seed):
    rng = random.Random(seed)
    writes = []

    async def scenario(server, clock):
        def delay():  # mostly quick, sometimes close to the limit of a lock check or beyond
            return rng.uniform(0, 0.05) if rng.random() < 0.95 else rng.uniform(0, 1.5 * FENCE_TIMEOUT)

        replicas = [Replica(name, server, writes, rng, delay) for name in ("a", "b")]
        for r in replicas:
            r.start()
        for _ in range(60):
            await asyncio.sleep(rng.uniform(1, 60))
            if rng.random() < 0.4:
                server.failover()  # the lock is free at once, whatever the old leader still does
            else:
                rng.choice(replicas).link.cut_until = clock.now + rng.uniform(1, 40)
        quiet = clock.now
        await asyncio.sleep(60)
        for r in replicas:
            await r.kill()
        assert writes[-1][0] > quiet + 40  # and somebody does control the devices

    world(scenario)
    assert handovers(writes) >= 5


def test_the_last_possible_write_is_over_before_the_successor_starts(world):
    """The lock moves right after it was proven, the answer takes as long as allowed, and the
    successor gets the lock at its first try."""
    writes, rng = [], random.Random(3)

    async def scenario(server, clock):
        a, b = (Replica(name, server, writes, rng) for name in ("a", "b"))
        a.tasks = [asyncio.create_task(a.election.run(a._elected, a._lost))]
        await asyncio.sleep(TAKEOVER_GRACE + 5)
        checked = a.election.last_ok
        while a.election.last_ok == checked:  # the loop's own check is just over
            await asyncio.sleep(0.05)
        delays = iter([0.0, FENCE_TIMEOUT - 0.05])
        a.link.delay = lambda: next(delays, 0.01)
        write = asyncio.create_task(a.write())
        await asyncio.sleep(0.01)
        server.failover()
        b.start()
        await write
        await asyncio.sleep(TAKEOVER_GRACE + 10)
        await a.kill()
        await b.kill()

    world(scenario)
    assert handovers(writes) == 1


def test_a_dead_leader_is_replaced(world):
    writes, rng = [], random.Random(1)

    async def scenario(server, clock):
        a, b = (Replica(name, server, writes, rng) for name in ("a", "b"))
        a.start()
        await asyncio.sleep(1)
        b.start()
        await asyncio.sleep(30)
        assert {name for _, name in writes} == {"a"}
        assert writes[0][0] >= TAKEOVER_GRACE  # also the very first leader waits: the pod before may still write
        a.link.cut_until = float("inf")  # the node is gone, without a goodbye
        await a.kill()
        died = clock.now
        await asyncio.sleep(SESSION_TIMEOUT_S + TAKEOVER_GRACE + 10)
        assert writes[-1][1] == "b" and writes[-1][0] > died
        await b.kill()

    world(scenario)
    assert handovers(writes) == 1


def test_a_graceful_end_writes_while_leading_and_hands_over(world):
    """Rolling update: the old pod still sets the fallback current, then the new one takes over."""
    writes, rng = [], random.Random(2)

    async def scenario(server, clock):
        a, b = (Replica(name, server, writes, rng) for name in ("a", "b"))
        a.start()
        await asyncio.sleep(TAKEOVER_GRACE + 10)
        b.start()
        await asyncio.sleep(5)

        async def graceful():
            await asyncio.sleep(1)
            await a.write()  # not refused: nobody else can have the lock yet

        await a.election.shutdown(graceful)
        ended = clock.now
        assert server.holder is None and not a.election.leading
        with pytest.raises(NotLeader):
            await a.write()
        await asyncio.sleep(TAKEOVER_GRACE + 10)
        assert a.tasks[0].done()  # never a candidate again
        assert writes[-1][1] == "b" and ended + TAKEOVER_GRACE <= next(t for t, name in writes if name == "b")
        await a.kill()
        await b.kill()

    world(scenario)
    assert handovers(writes) == 1


def test_a_leader_without_its_devices_hands_the_role_to_the_other_replica(world):
    """No device answers it (its node lost the way to the site): the engine gives the role away."""
    writes, rng = [], random.Random(3)

    async def scenario(server, clock):
        a, b = (Replica(name, server, writes, rng) for name in ("a", "b"))
        a.start()
        await asyncio.sleep(TAKEOVER_GRACE + 10)
        b.start()
        await asyncio.sleep(5)
        await a.election._step_down("keine Gerätedaten", hold_off=HAND_OFF)
        await asyncio.sleep(HAND_OFF)
        assert b.election.leading and not a.election.leading
        await asyncio.sleep(TAKEOVER_GRACE + 10)
        assert writes[-1][1] == "b"
        await a.kill()
        await b.kill()

    world(scenario)
    assert handovers(writes) == 1


def test_a_replica_that_is_shutting_down_takes_no_role(world):
    """It would control the devices without ever handing them back."""
    writes, rng = [], random.Random(4)

    async def scenario(server, clock):
        a, b = (Replica(name, server, writes, rng) for name in ("a", "b"))
        a.start()
        await asyncio.sleep(1)
        b.start()
        await asyncio.sleep(5)

        async def graceful():
            await a.kill()
            server.failover()  # the lock is free while b still tidies up
            await asyncio.sleep(30)

        await b.election.shutdown(graceful)
        await asyncio.sleep(30)
        assert b.elected == 0 and server.holder is None
        await b.kill()

    world(scenario)


def lead(world, check):
    """check(replica, server, clock) with a replica that leads and may write."""

    async def scenario(server, clock):
        r = Replica("a", server, [], random.Random(0))
        election = asyncio.create_task(r.election.run(r._elected, r._lost))
        await asyncio.sleep(TAKEOVER_GRACE + 5)
        await r.write()
        await check(r, server, clock)
        election.cancel()

    world(scenario)


def test_a_lost_lock_refuses_the_write_and_ends_the_role_at_once(world):
    async def check(r, server, clock):
        server.failover()
        with pytest.raises(NotLeader):
            await r.write()
        assert not r.election.leading and not r.election.proven()
        await asyncio.sleep(0)
        assert r.lost == 1

    lead(world, check)


def test_a_lease_taken_over_by_another_epoch_refuses_the_write(world):
    async def check(r, server, clock):
        server.lease = ("b", server.lease[1] + 1)
        with pytest.raises(NotLeader):
            await r.write()
        assert not r.election.leading

    lead(world, check)


def test_one_slow_answer_refuses_the_write_but_keeps_the_role(world):
    async def check(r, server, clock):
        r.link.cut_until = clock.now + FENCE_TIMEOUT + 0.5
        with pytest.raises(NotLeader):
            await r.write()
        assert r.election.leading and r.lost == 0
        await asyncio.sleep(5)
        await r.write()

    lead(world, check)


@pytest.mark.parametrize("cause", ["network cut", "database hangs"])
def test_without_an_answer_the_role_ends_before_the_lock_can_move(world, cause):
    async def check(r, server, clock):
        proof = clock.now
        if cause == "network cut":
            r.link.cut_until = clock.now + 3600
        else:
            server.hangs = True  # a cancel request still gets through
        while r.election.leading and clock.now - proof < 60:
            await asyncio.sleep(0.1)
        assert clock.now - proof <= FENCE_WINDOW < SESSION_TIMEOUT_S

    lead(world, check)


def test_an_old_proof_is_no_proof(world, monkeypatch):
    """The pod stands still between the lock check and the write (no CPU time, paused VM)."""

    async def check(r, server, clock):
        r.election.require_sync_standby = True
        await r.write()

        async def standstill():
            clock.now += FRESH_PROOF + 0.5
            return True

        monkeypatch.setattr(r.election, "_sync_standby", standstill)
        with pytest.raises(NotLeader):
            await r.write()

    lead(world, check)


def test_an_isolated_primary_without_its_standby_does_not_write(world, monkeypatch):
    monkeypatch.setenv("HELIO_FENCE_SYNC_STANDBY", "true")

    async def check(r, server, clock):
        server.standby = False
        with pytest.raises(NotLeader, match="Standby"):
            await r.write()
        assert r.election.leading  # reading and booking go on
        server.standby = True
        await r.write()

    lead(world, check)
