import asyncio

from helio.config import Config
from helio.db import Database
from helio.engine import Engine
from helio.settings import Settings


def _engine(tmp_path):
    cfg = Config(data_dir=str(tmp_path), simulation=True, fetch_prices=False, simulator_port=1)
    db = Database(":memory:")
    return Engine(cfg, db, Settings(db, cfg))


def test_wallbox_change_resets_fallback_and_rebuild_waits_for_test(tmp_path):
    async def main():
        eng = _engine(tmp_path)
        await eng._build_drivers()
        eng.settings.set("charging", {"fallback_verified": True, "timeout_safe": True})
        restores = []

        async def restore():
            restores.append(1)

        eng.controller.restore = restore
        # an unrelated device edit: no restore, verification kept
        devices = eng.settings.get("devices")
        devices[0]["name"] = "SB links"
        eng.settings.set("devices", devices)
        await eng._build_drivers()
        assert restores == [] and eng.settings.get("charging")["fallback_verified"]
        # another wallbox address: restore the old one, test must be repeated
        devices = eng.settings.get("devices")
        next(d for d in devices if d["kind"] == "abb_terra_ac")["port"] = 1599
        eng.settings.set("devices", devices)
        # ... but not while a test runs
        eng.controller.test_running = lambda: True
        eng.drivers_before = list(eng.drivers)
        await eng.poll_once()
        assert eng._rebuild and eng.drivers == eng.drivers_before
        eng.controller.test_running = lambda: False
        await eng._build_drivers()
        charging = eng.settings.get("charging")
        assert restores == [1] and not charging["fallback_verified"] and charging["timeout_safe"] is None
        for d in eng.drivers:
            d.close()

    asyncio.run(main())


def test_fallback_result_is_stored(tmp_path):
    eng = _engine(tmp_path)
    eng._fallback_result({"fallback_verified": False, "timeout_safe": True})
    c = eng.settings.get("charging")
    assert c["fallback_verified"] is False and c["timeout_safe"] is True


def test_losing_leadership_inside_the_poll_loop_stops_it(tmp_path):
    """A fenced write in the poll loop leads to abandon() from that very task: the loop must
    end, not survive as a follower that keeps polling and booking."""

    async def main():
        eng = _engine(tmp_path)
        eng.publish_live = True
        eng.leading = True
        rounds = []

        async def poll_once(now=None):
            rounds.append(1)
            if len(rounds) == 2:
                await eng.abandon()  # what the fence's step-down does, from inside the loop
            return {}

        eng.poll_once = poll_once
        eng.config = Config(data_dir=str(tmp_path), simulation=True, fetch_prices=False, simulator_port=1, poll_interval=1.0)
        task = asyncio.create_task(eng._poll_loop())
        eng.tasks = [task]
        await asyncio.wait_for(task, timeout=5)
        assert not task.cancelled() and len(rounds) == 2 and eng.tasks == [] and not eng.leading

    asyncio.run(main())


def test_daily_notices_once_across_restarts(tmp_path):
    e = _engine(tmp_path)
    assert e._once_per_day("notified:daily_summary", "2026-12-01")
    assert not e._once_per_day("notified:daily_summary", "2026-12-01")
    # a new leader (same database) does not send it again
    e2 = Engine(e.config, e.db, e.settings)
    assert not e2._once_per_day("notified:daily_summary", "2026-12-01")
    assert e2._once_per_day("notified:daily_summary", "2026-12-02")


def test_charging_session_continues_across_a_restart(tmp_path):
    import asyncio
    import time

    e = _engine(tmp_path)
    t0 = time.time() - 120

    def snap(ev_w):
        return {"wallbox": {"plugged": True, "charging": True}, "ev_w": ev_w, "house_w": 0.0, "pv_w": 0.0,
                "bat_discharge_w": 0.0, "price_ct": 30.0}

    async def go():
        for i in range(0, 13):  # 60 s at 11 kW, 5 s steps
            await e._ev_tracking(snap(11000.0), t0 + i * 5)
        e._save_checkpoint(int((t0 + 60) * 1000))
        # the process dies; 30 s later the next run takes over
        e2 = Engine(e.config, e.db, e.settings)
        e2._resume_session()
        await e2._ev_tracking(snap(11000.0), t0 + 90)
        return e2.session["energy_wh"]

    energy = asyncio.run(go())
    assert abs(energy - 11000 * 90 / 3600) < 1  # the pause is counted, nothing twice


def test_reported_wallbox_fallback_survives_a_leader_change(tmp_path):
    e = _engine(tmp_path)
    e.controller.state.fallback_detected = True
    e._save_checkpoint(1_000)
    assert e.db.one("SELECT 1 AS x FROM runtime WHERE key=?", (f"notices:{e.source}",)) is None  # not restored yet
    e._notices_restored = True
    e._save_checkpoint(1_000)
    e2 = Engine(e.config, e.db, e.settings)
    assert not e2.controller.state.fallback_detected
    e2._restore_notices()
    assert e2.controller.state.fallback_detected


def test_restore_error_after_takeover_is_retried(tmp_path, monkeypatch):
    """One database error while taking over (a failover) must not stop polling for good."""
    import helio.cluster as cluster

    async def main():
        eng = _engine(tmp_path)
        eng.publish_live = True
        eng.lease_epoch = lambda: None
        eng.lease_ok = lambda: True
        monkeypatch.setattr(cluster, "TAKEOVER_GRACE", 0.0)
        tries = []

        def flaky():
            tries.append(1)
            if len(tries) == 1:
                raise RuntimeError("connection lost")
            return True

        eng._resume_session = flaky
        polls = []

        async def poll_once(now=None):
            polls.append(1)
            return {}

        eng.poll_once = poll_once
        await eng.start()
        for _ in range(40):
            if polls:
                break
            await asyncio.sleep(0.1)
        eng.leading = False
        for t in eng.tasks:
            t.cancel()
        assert len(tries) == 2 and polls

    asyncio.run(main())


def test_dead_leader_loop_steps_down(tmp_path):
    async def main():
        eng = _engine(tmp_path)
        eng.leading = True
        reasons = []

        async def step_down(reason):
            reasons.append(reason)

        eng.on_loop_failure = step_down

        async def broken():
            raise RuntimeError("boom")

        eng.tasks = [eng._supervised(broken, "poll")]
        await asyncio.sleep(0.05)
        assert reasons == ["Schleife poll beendet"]

    asyncio.run(main())


def test_leader_without_device_data_hands_the_role_on(tmp_path, monkeypatch):
    """A leader on a node that cannot reach the devices must not keep the role."""
    import helio.cluster as cluster
    import helio.engine as engine_mod

    async def main():
        eng = _engine(tmp_path)
        eng.publish_live = True
        eng.lease_epoch = lambda: None
        eng.lease_ok = lambda: True
        monkeypatch.setattr(cluster, "TAKEOVER_GRACE", 0.0)
        monkeypatch.setattr(engine_mod, "POLL_STALL", 0.3)
        eng._stall_limit = 0.3
        eng._restore_bucket = eng._restore_notices = eng._resume_session = lambda: True
        eng.drivers = [object()]
        calls = []

        async def step_down(reason, hold_off=0.0):
            calls.append((reason, hold_off))
            eng.leading = False

        eng.on_loop_failure = step_down
        eng.config = Config(data_dir=str(tmp_path), simulation=True, fetch_prices=False, simulator_port=1, poll_interval=0.1)

        async def poll_once(now=None):
            return {"has_data": False}

        eng.poll_once = poll_once
        eng.leading = True
        await asyncio.wait_for(eng._poll_loop(), timeout=5)
        assert len(calls) == 1 and calls[0][1] == cluster.HAND_OFF
        assert eng._stall_limit == 0.6  # doubles until data comes again

    asyncio.run(main())


def test_restore_reports_database_errors(tmp_path):
    """A database error while reading the hand-over entry propagates (the caller retries);
    an unreadable entry is skipped and never merged."""
    import pytest

    eng = _engine(tmp_path)
    real = eng.db.one

    def broken(*a, **k):
        raise RuntimeError("connection lost")

    eng.db.one = broken
    with pytest.raises(RuntimeError):
        eng._restore_bucket()
    eng.db.one = real
    eng.db.execute("INSERT INTO runtime (key, value, ts) VALUES (?, ?, 0)", (eng._bucket_key, "{not json"))
    assert eng._restore_bucket() is True and eng.accumulator._first is False


def test_all_devices_down_waits_for_a_hand_off_before_reporting(tmp_path):
    """In a cluster, nothing answering at all may be this node's route only: no offline
    notice until it outlasted a hand-off; the state is saved with the event."""
    import json
    import time as _t
    from types import SimpleNamespace

    from helio import engine as engine_mod

    async def main():
        eng = _engine(tmp_path)
        eng.publish_live = True
        eng.leading = True
        eng.lease_epoch = lambda: None
        eng.lease_ok = lambda: True
        eng._notices_restored = True
        eng._start_logged = True
        sent = []

        async def notify(rule, subject, message):
            sent.append(subject)

        eng.notifier = SimpleNamespace(notify=notify)
        eng.drivers = [SimpleNamespace(id="inv1", name="SB 3.0", state=SimpleNamespace(online=False, last_error="timeout", values={}))]
        for _ in range(5):
            await eng._device_events()
        assert eng.offline_reported == set()
        eng.all_down_since = _t.time() - engine_mod.POLL_STALL - 31
        await eng._device_events()
        await asyncio.sleep(0)
        assert eng.offline_reported == {"inv1"}
        row = eng.db.one("SELECT value FROM runtime WHERE key=?", (f"notices:{eng.source}",))
        assert json.loads(row["value"])["offline_reported"] == ["inv1"]

    asyncio.run(main())


def test_notify_off_sends_nothing_but_the_test(tmp_path, monkeypatch):
    from helio.notify import Notifier

    monkeypatch.setenv("HELIO_NOTIFY", "false")
    cfg = Config(data_dir=str(tmp_path), simulation=True, fetch_prices=False, simulator_port=1)
    calls = []
    n = Notifier(cfg, lambda: {"rules": {"device_offline": True}})
    n.channels = lambda: calls.append(1) or []
    assert asyncio.run(n.notify("device_offline", "x", "y")) == {} and calls == []
    asyncio.run(n.notify("device_offline", "x", "y", force=True))
    assert calls == [1]


def test_weekly_report_mail(tmp_path):
    e = _engine(tmp_path)
    e.db.execute("INSERT INTO daily (day, pv_wh, load_wh, import_wh, export_wh) VALUES ('2026-12-09', 8000, 6000, 1000, 3000)")
    sent = []

    async def notify(rule, subject, text, **extra):
        sent.append((rule, subject, text, extra))

    e.notifier.notify = notify
    asyncio.run(e._weekly_report("2026-12-13"))
    rule, subject, text, extra = sent[0]
    assert rule == "weekly_report" and subject == "Wochenbilanz 7.–13. Dezember 2026" and extra["tag"] == "Bericht"
    assert "8,0" in text and "8,0" in extra["html"] and ">Mi<" in extra["html"]
