"""The running core: polls the devices, keeps the live state, books energy, runs the
charging control, records events and sends notifications."""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any

from .config import Config
from . import cluster
from .controller import de, device_identity, fallback_verified, pause_allowed, MODES, ChargeController, ControlState
from .db import ENERGY_FIELDS, Database
from .devices import DRIVERS, AbbTerraAC, Driver, HelioObd, SmaEnergyMeter, SmaHybrid, SmaInverter, SmaStorage, make_driver
import httpx

from .analysis import CHANNEL_DAYS, Analysis, NoPlanes, ChannelRecorder, _meta_get, _meta_put, _short_error, fetch_expected, fetch_forecast, has_location, plane_key
from .energy import Accumulator, refresh_day
from .mail import report_html, week_label
from .notify import Notifier
from .prices import days_without_prices, fetch_prices, household_ct
from .settings import Settings
from .stats import Stats
from .timeutil import day_bounds, local_day, tz

log = logging.getLogger(__name__)
# a leader without any device answer for this long hands the role on (cluster only)
POLL_STALL = 90.0
POLL_STALL_MAX = 1800.0
# a graceful stop waits at most this long for its last bookings (terminationGracePeriodSeconds 45)
FINAL_WRITES_TIMEOUT = 10.0

HISTORY_KEYS = ("ts", "pv_w", "load_w", "import_w", "export_w", "bat_charge_w", "bat_discharge_w", "ev_w", "soc")
OFFLINE_AFTER = 3  # failed polls before a device counts as offline
EVENT_RULES = {
    "device_offline": "device_offline",
    "device_error": "device_error",
    "charge_start": "charge_start",
    "charge_end": "charge_end",
    "battery_full": "battery_full",
    "control_fallback": "control_fallback",
}


def _ac_power(inv: dict[str, Any]) -> float:
    """AC output of an inverter; for a hybrid the AC power (battery included). Without an AC
    value (NaN, e.g. while the battery charges from the grid) it is estimated from PV and
    battery power."""
    v = inv.get("values") or {}
    if not inv.get("hybrid"):
        return float(inv.get("power_w") or 0)
    ac = v.get("ac_power_w")
    if ac is not None:
        return float(ac)
    return float(v.get("power_w") or 0) + float(v.get("discharge_w") or 0) - float(v.get("charge_w") or 0)


class Engine:
    def __init__(self, config: Config, db: Database, settings: Settings):
        self.config = config
        self.db = db
        self.settings = settings
        self.zone = tz(config.timezone)
        self.source = "sim" if config.simulation else "live"
        self.drivers: list[Driver] = []
        self.accumulator = Accumulator(db, self.zone, self.source, battery_wh=self._battery_wh)
        self.controller = ChargeController(
            lambda: self.settings.get("charging"), self.event, db=db, on_fallback_result=self._fallback_result
        )
        self.controller.enabled = config.control_enabled
        self.shutting_down = False
        self.started_at: float | None = None
        self._bg: set[asyncio.Task] = set()
        self.notifier = Notifier(config, lambda: self.settings.get("notifications"))
        self.stats = Stats(db, self.zone, lambda: self.settings.get("tariff"))
        self.analysis = Analysis(db, self.zone, self.settings.get)
        self.analysis.weather_enabled = config.fetch_weather
        self.analysis.with_extra = self.stats._with_extra
        self.channels = ChannelRecorder(db, self.source)
        self.weather_status: dict[str, Any] = {}
        # the five minutes not yet written count on every page (day, month, year, total)
        self.stats.live_extra = self.live_bucket
        self.live: dict[str, Any] = {}
        self.history: collections.deque = collections.deque(maxlen=int(6 * 3600 / max(1.0, config.poll_interval)))
        self.subscribers: set[asyncio.Queue] = set()
        self.fail_counts: dict[str, int] = {}
        self.offline_reported: set[str] = set()
        # wall clock since when no device answers at all (cluster: maybe only this node's route)
        self.all_down_since: float | None = None
        self.last_status: dict[str, str] = {}
        self.session: dict[str, Any] | None = None
        self.was_plugged: bool | None = None
        self.was_charging = False
        self.battery_full_day: str | None = None
        self.tasks: list[asyncio.Task] = []
        # set by the app in a cluster: step down when a leader loop dies or gets no data
        self.on_loop_failure = None
        self._notices_restored = False
        self._data_mono = time.monotonic()
        self._stall_limit = POLL_STALL
        self.price_status: dict[str, Any] = {"last": None, "error": None, "count": 0}
        self._rebuild = True
        self._built_conf: dict[str, Any] = {}
        # cluster: the leader publishes its live state, the other replicas mirror it
        self.leading = False
        self.publish_live = False
        self.mirrored: dict[str, Any] = {}
        self._mirror_task: asyncio.Task | None = None
        self._pruned = 0.0
        self._bucket_key = f"bucket:{self.source}"
        # set by the app in a cluster: is the leader lock proven recently, and which epoch
        # is this leadership (cluster.py)
        self.lease_ok = lambda: True
        self.lease_epoch = lambda: None
        self.lease_holder = lambda: None
        self._price_now: dict[str, Any] | None = None
        self._price_now_at = 0.0
        # no booking and no device writes before this (monotonic): cluster.TAKEOVER_GRACE
        self.write_after = 0.0
        # database work of the leader in worker threads; abandon() waits for it
        self._work_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._charging_timeout = (settings.get("charging") or {}).get("comm_timeout_s")
        settings.on_change(self._settings_changed)

    # --- lifecycle ----------------------------------------------------------------------
    def _settings_changed(self, key: str) -> None:
        """Local saves and saves on another replica alike (settings.py). Listeners may run in
        a request or background thread: the change is applied on the event loop."""
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not loop:
                loop.call_soon_threadsafe(self._apply_settings_change, key)
                return
        self._apply_settings_change(key)

    def _apply_settings_change(self, key: str) -> None:
        if key == "devices":
            self._rebuild = True
        elif key == "charging":
            # new charging settings: write the target again, the timeout too if it changed
            self.controller.state.written_a = None
            # the fallback current may have changed: write the charger's fallback limit again
            self.controller.fallback_mismatch = 0
            timeout = self.settings.get("charging").get("comm_timeout_s")
            if timeout != self._charging_timeout:
                self.controller.state.timeout_set = False
            self._charging_timeout = timeout

    def _fallback_result(self, result: dict[str, Any]) -> None:
        """Result of the fallback test: fallback_verified (bool) and timeout_safe (bool, None =
        invalid test, not known), valid for the charger in fallback_device only."""
        safe = result.get("timeout_safe")
        values: dict[str, Any] = {"fallback_verified": bool(result.get("fallback_verified")), "timeout_safe": None if safe is None else bool(safe)}
        values["fallback_device"] = str(result.get("fallback_device") or "")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.settings.set("charging", values)
            return
        # off the event loop (a transaction under the cluster write lock)
        self.background(asyncio.to_thread(self._guarded, self.settings.set, "charging", values))

    @staticmethod
    def _control_identity(devices: list[dict[str, Any]]) -> dict[str, Any]:
        """What the control writes to: wallbox and storage with their connection. A change
        here needs a restore of the old device; other device edits do not."""
        keys = ("kind", "host", "port", "unit", "transport", "register_map", "allow_writes", "enabled")
        return {
            d["id"]: {k: d.get(k) for k in keys}
            for d in devices
            if d.get("kind") in ("abb_terra_ac", "sma_storage", "sma_hybrid") and d.get("enabled", True)
        }

    async def _build_drivers(self) -> None:
        devices = self.settings.get("devices")
        new_conf = self._control_identity(devices)
        if self.drivers and new_conf != self._built_conf:
            # leave the old devices as they were without the app before replacing them
            await self.controller.restore()
        old_wb = {k: v for k, v in self._built_conf.items() if v["kind"] == "abb_terra_ac"}
        new_wb = {k: v for k, v in new_conf.items() if v["kind"] == "abb_terra_ac"}
        strip = lambda m: {k: {x: y for x, y in v.items() if x != "allow_writes"} for k, v in m.items()}  # noqa: E731
        if self._built_conf and strip(old_wb) != strip(new_wb):
            # another charger (or another way to reach it): the fallback test must be repeated
            charging = self.settings.get("charging")
            if charging.get("fallback_verified") or charging.get("timeout_safe") is not None:
                await asyncio.to_thread(self._guarded, self.settings.set, "charging", {"fallback_verified": False, "timeout_safe": None})
                await self.event("warning", "control", "Wallbox-Verbindung geändert: Rückfalltest bitte wiederholen", notify=False)
        for d in self.drivers:
            d.close()
        self.drivers = [d for d in (make_driver(c) for c in self.settings.get("devices")) if d is not None]
        self.controller.wallbox = next((d for d in self.drivers if isinstance(d, AbbTerraAC)), None)
        self.controller.storage = next((d for d in self.drivers if isinstance(d, SmaStorage)), None)
        self.controller.state.timeout_set = False
        self._built_conf = new_conf
        self._rebuild = False

    async def start(self) -> None:
        """Become the active instance: poll, book, control."""
        self.leading = True
        self.shutting_down = False
        self._notices_restored = False
        self.started_at = time.time()
        self._loop = asyncio.get_running_loop()
        # a new leader in a cluster waits until the old one has stopped for sure
        self.write_after = time.monotonic() + (cluster.TAKEOVER_GRACE if self.publish_live else 0.0)
        if not self.publish_live:
            try:
                self._resume_session()
            except Exception:  # noqa: BLE001 - a new session starts at the next plug-in
                log.exception("Laufende Ladung nicht übernommen")
        # taking over from another replica: its last state, so a running charge is no news
        wb = (self.live or {}).get("wallbox") if self.publish_live else None
        if wb:
            self.was_plugged, self.was_charging = bool(wb.get("plugged")), bool(wb.get("charging"))
        if self.publish_live:
            self._take_over_tests()

        loops = [(self._poll_loop, "poll"), (self._price_loop, "prices"), (self._daily_loop, "daily"), (self._weather_loop, "weather")]
        if self.publish_live:
            loops.append((self._command_loop, "commands"))
        self.tasks = [self._supervised(fn, name) for fn, name in loops]

    def _supervised(self, fn, name: str) -> asyncio.Task:
        """A leader loop that ends with an error must not leave a leader that only holds
        the lock: in a cluster the replica steps down (another one takes over), alone the
        loop starts again after a pause."""
        task = asyncio.create_task(fn(), name=name)

        def done(t: asyncio.Task) -> None:
            if t.cancelled() or t.exception() is None or not self.leading or t not in self.tasks:
                return
            log.error("Leader-Schleife %s beendet: %r", name, t.exception())
            if self.on_loop_failure is not None:
                self.background(self.on_loop_failure(f"Schleife {name} beendet"))
                return

            async def again() -> None:
                await asyncio.sleep(10)
                if self.leading and t in self.tasks:
                    self.tasks[self.tasks.index(t)] = self._supervised(fn, name)

            self.background(again())

        task.add_done_callback(done)
        return task

    def _recording_gap(self) -> tuple[str, str] | None:
        """Last live sample before this start, if it lies more than 15 minutes back."""
        from datetime import datetime
        row = self.db.one("SELECT MAX(ts) AS ts FROM samples WHERE source=?", (self.source,))
        last = row["ts"] if row else None
        now = time.time()
        if not last or now - last < 900:
            return None
        fmt = lambda ts: datetime.fromtimestamp(ts, self.zone).strftime("%d.%m. %H:%M")  # noqa: E731
        return fmt(last + 300), fmt(now)

    async def abandon(self) -> None:
        """Leadership lost (another replica may already control): stop at once and touch no
        device. Nothing is restored, the five minutes in progress are not written (the new
        leader books them from its own start; a longer pause is filled from the counters)."""
        self.leading = False
        # never cancel or await the task running this (a fenced write inside the poll loop
        # can lead here); the loops also end on their own once leading is False
        me = asyncio.current_task()
        others = [t for t in self.tasks if t is not me]
        for t in others:
            t.cancel()
        for t in others:
            try:
                await t
            except asyncio.CancelledError:
                if me is not None and me.cancelling():
                    raise
            except Exception:  # noqa: BLE001
                pass
        self.tasks = []
        # a worker thread may still write (a bucket, the checkpoint): wait for it; new work
        # sees leading=False and does nothing
        got = await asyncio.to_thread(self._work_lock.acquire, True, 15.0)
        if got:
            self._work_lock.release()
        else:
            log.error("Datenbankarbeit des alten Leaders läuft noch")
        if self.controller._test_task is not None and not self.controller._test_task.done():
            self.controller._test_task.cancel()
        for d in self.drivers:
            d.close()
        self.drivers = []
        self.controller.wallbox = self.controller.storage = None
        self.controller.state = ControlState()
        self._built_conf = {}
        self._rebuild = True
        self.accumulator = Accumulator(self.db, self.zone, self.source, battery_wh=self._battery_wh)
        self.channels = ChannelRecorder(self.db, self.source)
        self.session = None
        self.was_plugged, self.was_charging = None, False

    async def stop(self) -> None:
        """Graceful end as the leader: restore the devices (still fenced), then hand over."""
        self.leading = False
        if self.drivers:
            try:
                # bounded: a slow database must not eat the time the device restore needs
                await asyncio.wait_for(self.event("info", "system", "Helio beendet", notify=False), timeout=3.0)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - shutting down regardless
                pass
        for t in self.tasks:
            t.cancel()
        for t in self.tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self.shutting_down = True
        # a running test restores its own state first, then the final restore follows
        await self.controller.cancel_test()
        await self.controller.restore()
        try:
            # bounded as well (the pod's grace period): what does not make it is covered by the
            # last round's hand-over entry, and a late commit fails on the next leader's epoch
            await asyncio.wait_for(asyncio.to_thread(self._guarded, self._final_writes, final=True), timeout=FINAL_WRITES_TIMEOUT)
        except asyncio.TimeoutError:
            log.error("Letzte Buchungen beim Beenden nicht rechtzeitig fertig")
        for d in self.drivers:
            d.close()

    def _final_writes(self) -> None:
        """Graceful stop: the open minutes, the charging session and the hand-over entry.
        The flushed row carries these minutes now; the next run bridges the pause from the
        last sample and adds to that row."""
        for step, what in ((self.accumulator.flush, "Fünf-Minuten-Wert"), (self._save_session, "Ladevorgang"),
                           (lambda: self._save_checkpoint(int(time.time() * 1000)), "Übergabe-Eintrag")):
            try:
                step()
            except Exception:
                log.exception("%s beim Beenden nicht gespeichert", what)

    # --- events -------------------------------------------------------------------------
    async def event(self, level: str, category: str, message: str, device: str | None = None, notify: bool = True, source: str | None = None, then=None) -> None:
        """`then`: more leader bookkeeping committed together with the event (the notice
        state), so a crash never leaves a sent notice the next leader does not know about."""
        # off the event loop: a slow database must not stall it (lock checks, /livez)
        sql = "INSERT INTO events (ts, level, category, device, message, source) VALUES (?,?,?,?,?,?)"
        params = (int(time.time()), level, category, device, message, source or self.source)
        if self.leading:
            # as the leader: under its epoch, a replaced leader logs nothing more
            def insert() -> bool:
                self.db.execute(sql, params)
                if then is not None:
                    then()
                return True

            if await asyncio.to_thread(self._guarded, insert) is not True:
                return  # replaced meanwhile: the new leader reports it, no mail from here
        else:
            await asyncio.to_thread(self.db.execute, sql, params)
        log.info("Ereignis [%s] %s: %s", level, category, message)
        rule = EVENT_RULES.get(category)
        if notify and rule:
            subject = message if len(message) < 70 else message[:67] + "…"
            self.background(self._notify(rule, subject, message))

    async def _notify(self, rule: str, subject: str, text: str) -> None:
        results = await self.notifier.notify(rule, subject, text)
        if any(result != "ok" for result in (results or {}).values()):
            await self.notifier.retry(results, rule, subject, text)

    def background(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        return task

    # --- polling ------------------------------------------------------------------------
    async def _until_writable(self) -> None:
        while self.leading and time.monotonic() < self.write_after:
            await asyncio.sleep(min(0.5, self.write_after - time.monotonic()))

    def _reset_accumulator(self) -> None:
        """Fresh bookkeeping from the last committed state: the hand-over entry of the last
        good round and the stored gap state (restart point, pending gap)."""
        self.accumulator = Accumulator(self.db, self.zone, self.source, battery_wh=self._battery_wh)
        try:
            self._restore_bucket()
        except Exception:  # noqa: BLE001 - at worst the pause becomes a gap estimate
            log.exception("Bucket nach Rollback nicht wiederhergestellt")
            self.accumulator._first = False  # never add to a row that may be written already

    def _restore_notices(self) -> bool:
        """What the previous run already reported (devices offline, error states, a car
        charging), so a restart or leader change does not notify it again."""
        # a database error propagates (the caller retries); only a broken entry is skipped
        row = self.db.one("SELECT value FROM runtime WHERE key=?", (f"notices:{self.source}",))
        try:
            data = json.loads(row["value"]) if row else None
        except (TypeError, ValueError):
            data = None
        self._notices_restored = True
        if not isinstance(data, dict):
            return True
        self.fail_counts = {str(k): int(v) for k, v in (data.get("fail_counts") or {}).items() if isinstance(v, int)}
        self.offline_reported = {str(x) for x in data.get("offline_reported") or []}
        self.last_status = {str(k): v for k, v in (data.get("last_status") or {}).items()}
        if data.get("was_plugged") is not None:
            self.was_plugged = bool(data["was_plugged"])
        self.was_charging = bool(data.get("was_charging"))
        since = data.get("all_down_since")
        self.all_down_since = float(since) if isinstance(since, (int, float)) else None
        if data.get("fallback_detected"):
            # the wallbox fallback was already reported: do not warn again after the hand-over
            self.controller.state.fallback_detected = True
        return True

    def _restore_bucket(self) -> bool:
        """The previous run (a restart, or a leader that crashed) left a bucket: continue it,
        so the minutes in between are bridged instead of lost."""
        # a database error propagates: the caller retries instead of starting without it
        row = self.db.one("SELECT value FROM runtime WHERE key=?", (self._bucket_key,))
        try:
            restored = bool(row) and self.accumulator.restore(json.loads(row["value"]), time.time())
        except (TypeError, ValueError, KeyError, AttributeError):
            log.exception("Übergabe-Eintrag der laufenden fünf Minuten unlesbar")
            restored = False
        if restored:
            log.info("Laufende fünf Minuten des vorherigen Laufs übernommen")
        elif row:
            # a hand-over entry that does not fit (a whole interval later, a clock behind
            # the previous run's, unreadable): never add a row it may have written already
            self.accumulator._first = False
        return True

    def _book_round(self, now: float, snap: dict[str, Any]) -> None:
        """One sample into the bookkeeping and the hand-over entry, in one transaction (in a
        cluster): a closed row and the entry that says it is closed commit together."""
        self.accumulator.add(now, snap)
        try:
            self.channels.add(now, [(d.id, d.state.values if d.state.online else None) for d in self.drivers])
        except Exception:  # noqa: BLE001 - the free charts must never stop the bookkeeping
            log.exception("Messwerte für die Analyse nicht gespeichert")
            self.channels.acc = {}
        checkpoint = self.accumulator.checkpoint()
        if checkpoint is not None:
            self._put_runtime(self._bucket_key, json.dumps(checkpoint), int(now * 1000))

    def _guarded(self, fn, *args, final: bool = False, reset: bool = False):
        """Database work of the leader, in a worker thread: only while still leading (for the
        final writes of a graceful stop: while the lock is still proven), in a transaction
        that commits only under this leadership's epoch, and abandon() waits until a running
        piece has finished."""
        with self._work_lock:
            if not (self.lease_ok() if final else self.still_leader()):
                return None
            epoch = self.lease_epoch() if self.publish_live else None
            if epoch is None:
                return fn(*args)
            from .db import StaleLeader

            try:
                with self.db.leader_tx(epoch, self.lease_holder()):
                    return fn(*args)
            except StaleLeader as exc:
                log.warning("Buchung verworfen, nicht mehr Leader: %s", exc)
                return None
            except Exception:
                # only for this leadership: a thread that outlived abandon() must not replace
                # the accumulator of the next one
                if self.leading and self.lease_epoch() == epoch and (reset or getattr(fn, "__self__", None) is self.accumulator):
                    # the round rolled back as a whole, but the bookkeeping in memory moved on
                    # (a closed bucket, a filled gap): start again from what is committed
                    self._reset_accumulator()
                raise

    async def _poll_loop(self) -> None:
        await self._until_writable()
        if self.leading and self.publish_live:
            # a battery hold the previous leader set: this one must know it to release it
            try:
                hold = await asyncio.to_thread(self.controller._persisted_hold)
                self.controller.hold_device = hold
                self.controller.state.storage_hold = hold is not None
            except Exception:  # noqa: BLE001
                log.exception("Batterie-Sperre des vorherigen Leaders nicht lesbar")
        # what the previous run left (after the takeover pause: the old leader has stopped
        # saving it). A database error here (a failover, a dropped connection) is retried:
        # polling without the hand-over could book the minutes in progress twice
        steps = [self._restore_bucket, self._restore_notices] + ([self._resume_session] if self.publish_live else [])
        delay = 1.0
        while self.leading and steps:
            try:
                # None: not proven leader this moment (or replaced): try again
                if await asyncio.to_thread(self._guarded, steps[0]) is True:
                    steps.pop(0)
                    delay = 1.0
                    continue
                await asyncio.sleep(1.0)
            except Exception:
                log.exception("Übernahme des vorherigen Laufs fehlgeschlagen, neuer Versuch in %.0f s", delay)
                await asyncio.sleep(delay)
                delay = min(30.0, delay * 2)
        self._data_mono = time.monotonic()
        while self.leading:
            started = time.monotonic()
            try:
                await self.poll_once()
            except Exception:
                log.exception("Abfrage fehlgeschlagen")
            if await self._stalled():
                return
            await asyncio.sleep(max(0.5, self.config.poll_interval - (time.monotonic() - started)))

    async def _stalled(self) -> bool:
        """In a cluster: no device answered for a while (this node cannot reach the site).
        Give the role to another replica instead of holding
        it without data. The limit doubles with every such step-down until data comes again,
        so when no replica gets through, the role settles instead of moving every minute."""
        if not (self.publish_live and self.on_loop_failure is not None and self.drivers and self.leading):
            return False
        quiet = time.monotonic() - self._data_mono
        if quiet <= self._stall_limit:
            return False
        log.error("Seit %.0f s keine Gerätedaten: Leader-Rolle wird abgegeben", quiet)
        self._stall_limit = min(POLL_STALL_MAX, self._stall_limit * 2)
        await self.on_loop_failure(f"keine Gerätedaten seit {quiet:.0f} s", hold_off=cluster.HAND_OFF)
        return True

    async def poll_once(self, now: float | None = None) -> dict[str, Any]:
        if self._rebuild and not self.controller.test_running():
            # never swap drivers under a running test (it holds its own wallbox object)
            await self._build_drivers()
        now = time.time() if now is None else now
        silenced = now < self.controller.silence_wallbox_until or self.controller.state.test is not None
        active = [d for d in self.drivers if not (silenced and isinstance(d, AbbTerraAC))]
        await asyncio.gather(*(d.update() for d in active))
        # prices from the database off the event loop, at most once a minute
        if not self._price_now or now - self._price_now_at >= 60:
            self._price_now = await asyncio.to_thread(self._price, now)
            self._price_now_at = now
        snap = self._snapshot(now)
        if snap.get("has_data"):
            self._data_mono = time.monotonic()
            self._stall_limit = POLL_STALL
        # the control loop runs first and on its own: bookkeeping errors (database, events)
        # must never stop it
        await self.controller.tick(snap, now)
        if self.publish_live and not self.still_leader():
            return snap  # leadership lost or unproven this round: book nothing
        snap["control"] = self.controller.state.as_dict()
        for step in (self._device_events, lambda: self._book(snap, now), lambda: self._ev_tracking(snap, now)):
            try:
                await step()
            except Exception:
                log.exception("Verbuchen fehlgeschlagen")
        try:
            snap["today"] = await asyncio.to_thread(self.today_totals)
        except Exception:
            log.exception("Tageswerte nicht lesbar")
            snap["today"] = {}
        self.live = snap
        point = {k: snap[k] for k in HISTORY_KEYS}
        self.history.append(point)
        self._push(snap)
        if self.still_leader():
            try:
                await asyncio.to_thread(self._guarded, self._save_checkpoint, int(float(snap["ts"]) * 1000))
            except Exception:
                log.exception("Übergabe-Eintrag nicht gespeichert")
        if self.publish_live and self.still_leader():
            try:
                await asyncio.to_thread(self._guarded, self._publish, snap, point)
            except Exception:
                log.exception("Live-Werte nicht veröffentlicht")
        return snap

    def still_leader(self) -> bool:
        """Leading here and, in a cluster, the lock confirmed within the fence window."""
        return not self.publish_live or (self.leading and self.lease_ok())

    def _push(self, snap: dict[str, Any]) -> None:
        for q in list(self.subscribers):
            if q.qsize() < 5:
                q.put_nowait(snap)

    # --- cluster: the leader publishes, the other replicas mirror ------------------------
    def runtime(self) -> dict[str, Any]:
        """What a replica without the devices needs for the API."""
        ctl = self.controller
        return {
            "live": self.live,
            "session": {k: v for k, v in self.session.items() if not k.startswith("_")} if self.session else None,
            "price_status": self.price_status,
            "control": {
                "state": ctl.state.as_dict(),
                "tests": ctl.state.history,
                "enabled": ctl.enabled,
                "wallbox_identity": ctl.wallbox_identity(),
                "storage_present": ctl.storage is not None,
                "storage_hybrid": ctl.storage_is_hybrid(),
            },
        }

    def _publish(self, snap: dict[str, Any], point: dict[str, Any]) -> None:
        now_ms = int(float(snap["ts"]) * 1000)
        self._put_runtime("live", json.dumps(self.runtime(), default=str), now_ms)
        self.db.execute("INSERT INTO live_history (ts, value) VALUES (?, ?) ON CONFLICT(ts) DO NOTHING", (now_ms, json.dumps(point)))
        if time.monotonic() - self._pruned > 600:
            self._pruned = time.monotonic()
            self.db.execute("DELETE FROM live_history WHERE ts < ?", (now_ms - cluster.HISTORY_SECONDS * 1000,))

    def _put_runtime(self, key: str, value: str, now_ms: int) -> None:
        """Upsert a runtime row; in a cluster only while the lease still carries this
        leadership's epoch, so a replaced leader cannot overwrite its successor's rows."""
        epoch = self.lease_epoch() if self.publish_live else None
        if epoch is None:
            self.db.execute(
                "INSERT INTO runtime (key, value, ts) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
                (key, value, now_ms),
            )
            return
        self.db.execute(
            "INSERT INTO runtime (key, value, ts) SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM leader_lease WHERE id = 1 AND epoch = ? AND holder = ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
            (key, value, now_ms, epoch, self.lease_holder()),
        )

    def _save_notices(self, now_ms: int) -> None:
        if not self._notices_restored:
            # only after this leadership read the previous state: a leader stopped during its
            # takeover pause must not overwrite it with empty state
            return
        notices = {
            "fail_counts": self.fail_counts, "offline_reported": sorted(self.offline_reported),
            "last_status": self.last_status, "was_plugged": self.was_plugged, "was_charging": self.was_charging,
            "fallback_detected": self.controller.state.fallback_detected, "all_down_since": self.all_down_since,
        }
        self._put_runtime(f"notices:{self.source}", json.dumps(notices), now_ms)

    def _save_checkpoint(self, now_ms: int) -> None:
        checkpoint = self.accumulator.checkpoint()
        if checkpoint is not None:
            self._put_runtime(self._bucket_key, json.dumps(checkpoint), now_ms)
        self._save_notices(now_ms)
        s = self.session
        if s and s.get("id") is not None:
            keys = ("id", "energy_wh", "pv_wh", "bat_wh", "max_power_w", "cost_eur", "_last", "_ev_w")
            self._put_runtime(f"session:{self.source}", json.dumps({k: s.get(k) for k in keys}), now_ms)

    def _take_over_tests(self) -> None:
        """The test history of the previous leader; a test it was running is lost with it and
        is listed as aborted, so it does not silently disappear."""
        c = (self.mirrored or {}).get("control") or {}
        tests = [t for t in (c.get("tests") or []) if isinstance(t, dict)]
        running = (c.get("state") or {}).get("test")
        if isinstance(running, dict):
            now = time.time()
            entry = dict(running)
            entry["log"] = list(entry.get("log") or []) + [{"ts": now, "text": "Abgebrochen: die steuernde Instanz hat während des Tests gewechselt"}]
            entry["result"] = "Abgebrochen: Wechsel der steuernden Instanz, Ergebnis unbekannt"
            entry["finished"] = now
            tests = [entry] + tests
        if tests:
            self.controller.state.history = tests[:10]

    def start_mirror(self) -> None:
        if self._mirror_task is None or self._mirror_task.done():
            self.started_at = self.started_at or time.time()
            self._mirror_task = asyncio.create_task(self._mirror_loop(), name="mirror")

    async def stop_mirror(self) -> None:
        task, self._mirror_task = self._mirror_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _mirror_loop(self) -> None:
        last = None
        try:
            since = int((time.time() - cluster.HISTORY_SECONDS) * 1000)
            rows = await asyncio.to_thread(self.db.query, "SELECT value FROM live_history WHERE ts >= ? ORDER BY ts", (since,))
            self.history.clear()
            self.history.extend(json.loads(r["value"]) for r in rows)
        except Exception:
            log.exception("Live-Verlauf nicht lesbar")
        while True:
            try:
                row = await asyncio.to_thread(self.db.one, "SELECT value, ts FROM runtime WHERE key='live'")
                if row and row["ts"] != last:
                    last = row["ts"]
                    self._apply_mirror(json.loads(row["value"]))
            except Exception:
                log.exception("Live-Werte des Leaders nicht lesbar")
            await asyncio.sleep(1.0)

    def _apply_mirror(self, blob: dict[str, Any]) -> None:
        self.mirrored = blob
        self.live = blob.get("live") or {}
        self.session = blob.get("session")
        self.price_status = blob.get("price_status") or self.price_status
        if self.live.get("ts") is not None:
            point = {k: self.live.get(k) for k in HISTORY_KEYS}
            if not self.history or (self.history[-1].get("ts") or 0) < point["ts"]:
                self.history.append(point)
            self._push(self.live)

    def control_view(self, conf: dict[str, Any]) -> dict[str, Any]:
        """Charging state for the API, from the controller here or from the leader."""
        if self.leading or not self.publish_live:
            ctl = self.controller
            identity = ctl.wallbox_identity()
            return {
                "state": ctl.state.as_dict(), "tests": ctl.state.history, "enabled": ctl.enabled,
                "identity": identity, "verified": ctl.verified(conf), "pause_allowed": ctl.pause_allowed(conf), "timeout_safe": ctl.timeout_safe(conf),
                "storage_control_supported": ctl.storage is None or not ctl.storage_is_hybrid(),
            }
        c = (self.mirrored.get("control") or {})
        identity = self._settings_wallbox_identity()
        same = identity is None or conf.get("fallback_device") == identity
        return {
            "state": c.get("state") or ControlState().as_dict(), "tests": c.get("tests") or [],
            "enabled": c.get("enabled", self.config.control_enabled), "identity": identity,
            "verified": fallback_verified(conf, identity), "pause_allowed": pause_allowed(conf, identity), "timeout_safe": conf.get("timeout_safe") if same else None,
            "storage_control_supported": not c.get("storage_present") or not c.get("storage_hybrid"),
        }

    def _settings_wallbox_identity(self) -> str | None:
        """The charger the leader drives, from the settings (a replica has no drivers)."""
        from .settings import blocked_host
        for conf in self.settings.get("devices"):
            cls = DRIVERS.get(conf.get("kind", ""))
            if cls is not None and issubclass(cls, AbbTerraAC) and conf.get("enabled", True) and conf.get("host") and not blocked_host(conf.get("host")):
                return device_identity(conf)
        return None

    async def run_command(self, kind: str, payload: dict[str, Any]) -> Any:
        """Actions only the leader carries out; raises RuntimeError with a message."""
        if kind == "charging_test":
            return self.controller.start_test(payload["kind"], payload.get("amps"), int(payload.get("duration", 60)))
        raise RuntimeError(f"unbekannter Auftrag {kind}")

    async def command(self, kind: str, payload: dict[str, Any]) -> Any:
        """Run here when this replica leads, otherwise queue it for the leader and wait."""
        if self.leading or not self.publish_live:
            return await self.run_command(kind, payload)
        command_id = await asyncio.to_thread(cluster.queue_command, self.db, kind, payload)
        out = await cluster.wait_command(self.db, command_id)
        if out.get("error"):
            raise RuntimeError(out["error"])
        return out.get("result")

    async def _command_loop(self) -> None:
        await self._until_writable()
        while self.leading:
            try:
                for cmd in await asyncio.to_thread(self._guarded, cluster.take_commands, self.db) or []:
                    try:
                        result = await self.run_command(cmd["kind"], cmd["payload"])
                        await asyncio.to_thread(self._guarded, cluster.finish_command, self.db, cmd["id"], result)
                    except Exception as exc:  # noqa: BLE001 - reported to the asking replica
                        await asyncio.to_thread(self._guarded, cluster.finish_command, self.db, cmd["id"], None, str(exc))
            except Exception:
                log.exception("Aufträge nicht lesbar")
            await asyncio.sleep(0.5)

    def _gap_tracked(self) -> bool:
        return self.accumulator.gaps is not None and bool(
            self.db.one("SELECT 1 AS x FROM meta WHERE key=?", (f"last_point:{self.source}",))
        )

    def _battery_wh(self) -> float | None:
        kwh = (self.settings.get("site") or {}).get("battery_kwh")
        return float(kwh) * 1000 if kwh else None

    async def _book(self, snap: dict[str, Any], now: float) -> None:
        if snap["has_data"] and self.still_leader():
            # off the event loop: a slow database must not delay the lock checks
            await asyncio.to_thread(self._guarded, self._book_round, now, snap, reset=True)
        gaps = self.accumulator.gaps
        while gaps is not None and gaps.filled:
            await self._gap_event(gaps.filled.pop(0))

    async def _gap_event(self, info: dict[str, Any]) -> None:
        from datetime import datetime
        a = datetime.fromtimestamp(info["from"], self.zone)
        b = datetime.fromtimestamp(info["to"], self.zone)
        kwh = lambda wh: f"{wh / 1000:.2f}".replace(".", ",")  # noqa: E731
        if a.date() == b.date():
            when = f"am {a:%d.%m.} von {a:%H:%M} bis {b:%H:%M} Uhr"
        else:
            when = f"vom {a:%d.%m.} {a:%H:%M} Uhr bis {b:%d.%m.} {b:%H:%M} Uhr"
        if not info.get("rows"):
            await self.event(
                "warning", "system",
                f"Helio war {when} nicht mit den Geräten verbunden. Die Werte ließen sich nicht schätzen, weil "
                f"{info.get('reason', 'Zählerstände fehlen')}. Ein Import aus dem Sunny Portal kann die Lücke füllen.",
                notify=False,
            )
            return
        msg = (
            f"Helio war {when} nicht mit den Geräten verbunden. Die Werte sind aus den Zählerständen geschätzt: "
            f"Erzeugung {kwh(info['pv_wh'])} kWh, Verbrauch {kwh(info['load_wh'])} kWh, "
            f"Netzbezug {kwh(info['import_wh'])} kWh, Einspeisung {kwh(info['export_wh'])} kWh. "
            "Ein Import aus dem Sunny Portal ersetzt die geschätzten Werte."
        )
        if info.get("battery_unknown"):
            msg += " Ohne Batteriekapazität (Einstellungen → Anlage) ist die Erzeugung des Hybrid-Wechselrichters unbekannt und fehlt."
        elif not info.get("complete"):
            msg += " Weil nicht alle Wechselrichter erreichbar waren, sind Erzeugung und Verbrauch zu niedrig."
        await self.event("info", "system", msg, notify=False)

    def _snapshot(self, now: float) -> dict[str, Any]:
        inverters: dict[str, Any] = {}
        counters: dict[str, float | None] = {}
        storage = wallbox = meter = inverter_grid = None
        vehicles: list[dict[str, Any]] = []
        for d in self.drivers:
            if isinstance(d, HelioObd):
                # never written to. The charging control uses the state of charge of the car at
                # the wallbox for "laden bis"/"mindestens" (controller.car_rule). The adapter sleeps
                # while the car rests: its last values are kept, with the time of the measurement
                st = d.state
                vehicles.append({"id": d.id, "name": d.name, "online": st.online, "last_ok": st.last_ok, **(st.values or {})})
                continue
            v = d.state.values if d.state.online else None
            if isinstance(d, (SmaInverter, SmaHybrid)):
                # a hybrid is a generator (its PV inputs) and the storage at the same time
                inverters[d.id] = {"name": d.name, "online": d.state.online, "power_w": (v or {}).get("power_w", 0), "day_wh": (v or {}).get("day_wh"), "values": v, "hybrid": isinstance(d, SmaHybrid)}
                if v:
                    if not isinstance(d, SmaHybrid):
                        counters["inv_total:" + d.id] = v.get("total_wh")
                    else:
                        # the hybrid's total yield counts AC output (battery included): its
                        # PV energy is integrated from the DC power; the AC counter only
                        # serves to estimate recording gaps (gaps.py)
                        counters["inv_ac_total:" + d.id] = v.get("total_wh")
                    if inverter_grid is None and "grid_import_w" in v:
                        inverter_grid = v
            if isinstance(d, SmaInverter):
                continue
            if isinstance(d, SmaStorage):
                storage = v
                if v:
                    counters["grid_import_total_wh"] = v.get("grid_import_total_wh")
                    counters["grid_export_total_wh"] = v.get("grid_export_total_wh")
                    counters["bat_charge_total_wh"] = v.get("charge_total_wh")
                    counters["bat_discharge_total_wh"] = v.get("discharge_total_wh")
            elif isinstance(d, AbbTerraAC):
                wallbox = v
            elif isinstance(d, SmaEnergyMeter):
                meter = v
        if self.controller.test_running() or now < self.controller.silence_wallbox_until:
            # the charger is not read during a test: its last values would freeze ev_w, the
            # session and the battery decision for minutes
            wallbox = None
        # grid values: relayed by an inverter, else energy meter (Speedwire), else storage
        grid = next((g for g in (inverter_grid, meter, storage) if g is not None and "grid_import_w" in g), None)
        if grid is not None:
            counters["grid_import_total_wh"] = grid.get("grid_import_total_wh")
            counters["grid_export_total_wh"] = grid.get("grid_export_total_wh")
        _mark_vehicle_at_wallbox(vehicles, wallbox, now)
        pv = float(sum(i["power_w"] or 0 for i in inverters.values()))
        imp = float((grid or {}).get("grid_import_w", 0) or 0)
        exp = float((grid or {}).get("grid_export_w", 0) or 0)
        charge = float((storage or {}).get("charge_w", 0) or 0)
        discharge = float((storage or {}).get("discharge_w", 0) or 0)
        ev = float((wallbox or {}).get("power_w", 0) or 0)
        hybrids = [i for i in inverters.values() if i.get("hybrid") and i["online"]]
        if hybrids and all(i["online"] for i in inverters.values()):
            # the hybrid's AC power already contains the battery, so the AC side is exact
            # (no conversion losses between PV, battery and AC in the balance)
            ac = sum(_ac_power(i) for i in inverters.values())
            load = max(0.0, ac + imp - exp)
            load_ac = True
        else:
            load_ac = False
            load = max(0.0, pv + imp + discharge - exp - charge)
        return {
            "ts": now,
            "simulation": self.config.simulation,
            "has_data": storage is not None or meter is not None or any(i["online"] for i in inverters.values()),
            # without grid or battery values the house consumption is incomplete: the UI
            # marks it, and it is booked as measured anyway (the best available value)
            "grid_known": grid is not None,
            "battery_known": storage is not None,
            "load_estimated": grid is None or (storage is None and self._storage_configured()),
            "pv_w": round(pv, 1),
            "import_w": imp,
            "export_w": exp,
            "grid_w": imp - exp,
            "bat_charge_w": charge,
            "bat_discharge_w": discharge,
            "battery_w": discharge - charge,
            "ev_w": ev,
            "load_w": round(load, 1),
            "load_from_ac": load_ac,
            "house_w": round(max(0.0, load - ev), 1),
            "soc": (storage or {}).get("soc"),
            "inverters": inverters,
            "storage": storage,
            "wallbox": wallbox,
            # car batteries from the helio-obd adapters: soc, soc_time, online, at_wallbox, ...
            "vehicles": vehicles,
            # the first adapter (None without one), kept for older clients
            "vehicle": vehicles[0] if vehicles else None,
            "counters": counters,
            "devices": [d.state.as_dict() for d in self.drivers],
            **(self._price_now if self._price_now and now - self._price_now_at < 60 else self._price(now)),
        }

    def _price(self, now: float) -> dict[str, Any]:
        # a database problem with prices must never take the snapshot (and the control) down
        try:
            return {"price_ct": self.current_price_ct(now), "price_kind": self.price_kind(now)}
        except Exception:
            log.exception("Preis nicht lesbar")
            return {"price_ct": 0.0, "price_kind": "fallback"}

    def _storage_configured(self) -> bool:
        return any(isinstance(d, SmaStorage) for d in self.drivers)

    def price_kind(self, now: float) -> str:
        """fixed (own tariff), exchange (day-ahead price available) or fallback (no price)."""
        if self.settings.get("tariff")["import_mode"] == "fixed":
            return "fixed"
        row = self.db.one("SELECT ts FROM prices WHERE ts <= ? ORDER BY ts DESC LIMIT 1", (int(now),))
        return "exchange" if row and now - row["ts"] < 3600 else "fallback"

    def current_price_ct(self, now: float) -> float:
        row = self.db.one("SELECT eur_mwh, ts FROM prices WHERE ts <= ? ORDER BY ts DESC LIMIT 1", (int(now),))
        eur = row["eur_mwh"] if row and now - row["ts"] < 3600 else None
        return round(household_ct(eur, self.settings.get("tariff")), 2)

    _today_cache: dict[str, float] | None = None

    def live_bucket(self) -> tuple[str, dict[str, float]] | None:
        """Energy of the five-minute interval that is not written yet, with its day. None
        when there is none, or the day is an imported daily value (already complete)."""
        if self.leading or not self.publish_live:
            acc = self.accumulator
            with acc._lock:  # a worker thread adds to it meanwhile: read a copy
                b = acc.bucket
                if b is None:
                    return None
                start, integrated, inv_integrated = b.start, dict(b.integrated), dict(b.inv_integrated)
        else:
            b = self._mirrored_bucket()
            if b is None:
                return None
            start, integrated, inv_integrated = b.start, b.integrated, b.inv_integrated
        day = local_day(start, self.zone)
        row = self.db.one("SELECT source FROM daily WHERE day=?", (day,))
        if row and row["source"] in ("import", "import_month"):
            return None
        e = {f: 0.0 for f in ENERGY_FIELDS}
        e["pv_wh"] = sum(inv_integrated.values()) if inv_integrated else integrated.get("pv_w", 0.0)
        for f, k in (("import_wh", "import_w"), ("export_wh", "export_w"), ("bat_charge_wh", "bat_charge_w"),
                     ("bat_discharge_wh", "bat_discharge_w"), ("ev_wh", "ev_w"), ("load_wh", "load_w")):
            e[f] = integrated.get(k, 0.0)
        return day, e

    def _mirrored_bucket(self):
        """A follower: the leader's open bucket from its checkpoint (read at most once a
        second), so every replica shows the same totals for today."""
        from .energy import Bucket

        now = time.monotonic()
        cached = getattr(self, "_mirror_bucket_cache", None)
        if cached is not None and now - cached[0] < 1.0:
            return cached[1]
        bucket = None
        try:
            row = self.db.one("SELECT value FROM runtime WHERE key=?", (self._bucket_key,))
            data = json.loads(row["value"]) if row else None
            if data and not data.get("flushed") and data.get("bucket"):
                bucket = Bucket(**data["bucket"])
                if time.time() - float(bucket.last_ts or 0) > 2 * 300:
                    bucket = None  # no leader is measuring: nothing open
        except Exception:  # noqa: BLE001 - totals without the open minutes
            bucket = None
        self._mirror_bucket_cache = (now, bucket)
        return bucket

    def today_totals(self) -> dict[str, float]:
        day = local_day(time.time(), self.zone)
        row = self.db.one("SELECT * FROM daily WHERE day=?", (day,)) or {}
        totals = {f: float(row.get(f) or 0.0) for f in ENERGY_FIELDS}
        extra = self.live_bucket()
        if extra and extra[0] == day:
            for f, v in extra[1].items():
                totals[f] += v
        totals = {k: round(v, 1) for k, v in totals.items()}
        from .stats import kpis

        totals.update({k: v for k, v in kpis(totals).items()})
        totals["pv_peak_w"] = row.get("pv_peak_w")
        return totals

    async def _device_events(self) -> None:
        if not getattr(self, "_start_logged", False) and self.drivers:
            self._start_logged = True
            # adapters that sleep on purpose (helio-obd) are not counted
            awake = [d for d in self.drivers if not getattr(d, "sleepy", False)]
            online = sum(1 for d in awake if d.state.online)
            msg = f"Helio gestartet, {online} von {len(awake)} Geräten erreichbar"
            # with stored counters the gap gets its own event once it is estimated
            gap = None if await asyncio.to_thread(self._gap_tracked) else await asyncio.to_thread(self._recording_gap)
            if gap:
                msg += f". Keine Aufzeichnung von {gap[0]} bis {gap[1]}"
            await self.event("info", "system", msg, notify=False)
        now = time.time()
        save = lambda: self._save_notices(int(now * 1000))  # noqa: E731
        if self.publish_live and self.drivers and not any(d.state.online for d in self.drivers):
            # nothing answers: in a cluster maybe only this node's route to the site. Report it
            # only once it outlasted a hand-off to another replica (POLL_STALL), so a node
            # problem does not send "offline" and "back again" for every device
            if self.all_down_since is None:
                self.all_down_since = now
            hold_back = now - self.all_down_since < POLL_STALL + 30
        else:
            self.all_down_since = None
            hold_back = False
        for d in self.drivers:
            if getattr(d, "sleepy", False):
                continue  # asleep is its normal state: no offline or back-online notices
            st = d.state
            if st.online:
                self.fail_counts[d.id] = 0
                if d.id in self.offline_reported:
                    self.offline_reported.discard(d.id)
                    try:
                        await self.event("info", "device_offline", f"{d.name} ist wieder erreichbar", d.id, then=save)
                    except Exception:
                        self.offline_reported.add(d.id)  # not booked: report it next round
                        raise
                status = st.values.get("status")
                if status and self.last_status.get(d.id) not in (None, status) and status in ("Fehler", "Warnung"):
                    await self.event("error" if status == "Fehler" else "warning", "device_error", f"{d.name}: Zustand {status}", d.id)
                if isinstance(d, AbbTerraAC) and st.values.get("error_code"):
                    if self.last_status.get(d.id + ":err") != str(st.values["error_code"]):
                        await self.event("error", "device_error", f"{d.name}: Fehlercode {st.values['error_code']}", d.id)
                    self.last_status[d.id + ":err"] = str(st.values["error_code"])
                elif isinstance(d, AbbTerraAC) and st.values.get("error_code") == 0:
                    self.last_status.pop(d.id + ":err", None)  # gone: the same fault is news again
                if status:
                    self.last_status[d.id] = status
            else:
                self.fail_counts[d.id] = self.fail_counts.get(d.id, 0) + 1
                if self.fail_counts[d.id] >= OFFLINE_AFTER and d.id not in self.offline_reported and not hold_back:
                    self.offline_reported.add(d.id)
                    try:
                        await self.event("warning", "device_offline", f"{d.name} ist nicht erreichbar ({st.last_error})", d.id, then=save)
                    except Exception:
                        self.offline_reported.discard(d.id)  # not booked: report it next round
                        raise

    # --- charging sessions --------------------------------------------------------------
    def _resume_session(self) -> bool:
        """The open charging session, with the state the previous run handed over each round
        (session:<source> in runtime): its last sample, so the pause up to now is counted."""
        row = self.db.one("SELECT * FROM ev_sessions WHERE end_ts IS NULL AND source=? ORDER BY id DESC LIMIT 1", (self.source,))
        self.session = None
        if not row:
            return True
        saved = self.db.one("SELECT value FROM runtime WHERE key=?", (f"session:{self.source}",))
        self.session = dict(row) | {"_last": None, "_ev_w": None}
        try:
            data = json.loads(saved["value"]) if saved else None
        except (TypeError, ValueError):  # continue from the saved row
            data = None
        if isinstance(data, dict) and data.get("id") == row["id"]:
            last = data.get("_last")
            # newer than the row (saved once a minute), and no gap the counters estimate
            if isinstance(last, (int, float)) and 0 <= time.time() - last <= 2 * 300:
                for k in ("energy_wh", "pv_wh", "bat_wh", "max_power_w", "cost_eur"):
                    if isinstance(data.get(k), (int, float)):
                        self.session[k] = data[k]
                self.session["_last"], self.session["_ev_w"] = last, data.get("_ev_w")
        return True

    def _open_session(self, start: int, mode: str) -> dict[str, Any]:
        """A new charging session, or the open one a round whose commit answer got lost
        (it was committed after all) already created: never two open sessions."""
        row = self.db.one(
            "SELECT * FROM ev_sessions WHERE end_ts IS NULL AND source=? AND start_ts >= ? ORDER BY id DESC LIMIT 1",
            (self.source, start - 600),
        )
        if row:
            return dict(row) | {"_last": None, "_ev_w": None}
        new_id = self.db.insert("INSERT INTO ev_sessions (start_ts, mode, source) VALUES (?,?,?)", (start, mode, self.source))
        return {"id": new_id, "start_ts": start, "energy_wh": 0.0, "pv_wh": 0.0, "bat_wh": 0.0, "max_power_w": 0.0, "cost_eur": 0.0, "_last": None}

    async def _ev_tracking(self, snap: dict[str, Any], now: float) -> None:
        wb = snap.get("wallbox")
        if wb is None:
            return
        plugged, charging = bool(wb.get("plugged")), bool(wb.get("charging"))
        mode = self.settings.get("charging")["mode"]
        if plugged and self.session is None:
            opened = await asyncio.to_thread(self._guarded, self._open_session, int(now), mode)
            if opened is None:
                return  # not the leader any more
            self.session = opened
        if self.session is not None:
            s = self.session
            if s.get("_last") is not None:
                # a pause (slow round, restart, leader change) is bridged like the five-minute
                # rows: linear between the last sample and this one
                away = now - s["_last"]
                dt = max(0.0, min(away, 600.0))
                prev_w = s.get("_ev_w")
                ev_w = (prev_w + snap["ev_w"]) / 2 if isinstance(prev_w, (int, float)) and dt > 30 else snap["ev_w"]
                e = ev_w * dt / 3600
                # the wallbox was away for longer: what its own counter counted meanwhile
                counted = _counted(s.get("_wh"), wb.get("session_wh"), away) if away > 600 else None
                if counted is not None:
                    dt, e = counted / ev_w * 3600 if ev_w > 0 else 0.0, counted
                house = snap["house_w"]
                pv_share = max(0.0, min(ev_w, snap["pv_w"] - house))
                bat_share = max(0.0, min(ev_w - pv_share, snap["bat_discharge_w"]))
                s["energy_wh"] += e
                s["pv_wh"] += pv_share * dt / 3600
                s["bat_wh"] += bat_share * dt / 3600
                grid_wh = max(0.0, e - (pv_share + bat_share) * dt / 3600)
                feed = self.settings.get("tariff")["feedin_ct"] / 100
                s["cost_eur"] = (s.get("cost_eur") or 0.0) + grid_wh / 1000 * snap["price_ct"] / 100 + (pv_share + bat_share) * dt / 3600 / 1000 * feed
            s["_last"] = now
            s["_ev_w"] = snap["ev_w"]
            s["_wh"] = wb.get("session_wh")
            s["max_power_w"] = max(s.get("max_power_w") or 0.0, snap["ev_w"])
            if charging and not self.was_charging:
                await self.event("info", "charge_start", f"Auto lädt mit {de(snap['ev_w'] / 1000)} kW (Modus {MODES.get(mode, mode)})", "wallbox")
            if not plugged:
                # closed in memory only once the database has it (else the next round retries)
                if await asyncio.to_thread(self._guarded, self._finish_session, now):
                    self.session = None
                else:
                    return
                share = (s["pv_wh"] + s["bat_wh"]) / s["energy_wh"] * 100 if s["energy_wh"] > 0 else 0
                if s["energy_wh"] > 50:
                    await self.event(
                        "info", "charge_end",
                        f"Ladevorgang beendet: {de(s['energy_wh'] / 1000)} kWh geladen, {share:.0f} % aus PV und Batterie, ca. {de(s['cost_eur'], 2)} €",
                        "wallbox",
                    )
            elif int(now) % 60 < self.config.poll_interval:
                await asyncio.to_thread(self._guarded, self._save_session)
        self.was_plugged, self.was_charging = plugged, charging

    def _save_session(self) -> None:
        s = self.session
        if s:
            self.db.execute(
                "UPDATE ev_sessions SET energy_wh=?, pv_wh=?, bat_wh=?, max_power_w=?, cost_eur=? WHERE id=?",
                (round(s["energy_wh"], 1), round(s["pv_wh"], 1), round(s["bat_wh"], 1), s["max_power_w"], round(s.get("cost_eur") or 0, 2), s["id"]),
            )

    def _finish_session(self, now: float) -> bool:
        self._save_session()
        self.db.execute("UPDATE ev_sessions SET end_ts=? WHERE id=?", (int(now), self.session["id"]))
        return True

    # --- background ---------------------------------------------------------------------
    async def _price_loop(self) -> None:
        if not self.config.fetch_prices:
            return
        looked_back: date | None = None
        while self.leading:
            try:
                n = await fetch_prices(self.db, self.config.price_api_url, self.zone)
                self.price_status = {"last": time.time(), "error": None, "count": n}
            except Exception as exc:
                self.price_status = {"last": time.time(), "error": str(exc), "count": 0}
                log.warning("Strompreise nicht abrufbar: %s", exc)
                await asyncio.sleep(300)  # try again soon, not in an hour
                continue
            today = datetime.now(self.zone).date()
            if looked_back != today:
                # once a day (and after a start) also the prices an outage left out
                try:
                    back = await asyncio.to_thread(days_without_prices, self.db, self.zone, time.time())
                    if back > 1:
                        await fetch_prices(self.db, self.config.price_api_url, self.zone, days_back=back)
                    looked_back = today
                except Exception as exc:  # noqa: BLE001 - again in an hour
                    log.warning("Ältere Strompreise nicht abrufbar: %s", exc)
            await asyncio.sleep(3600)

    async def _weather_loop(self) -> None:
        """Yield forecast (Open-Meteo, hourly) and expected yield (PVGIS, monthly or when the
        location or a roof area changes); both only with the site's coordinates. The loop
        looks every minute, so a new location or roof area is fetched right away; a failed
        fetch waits (10 minutes, a day when PVGIS refuses the place)."""
        if not self.config.fetch_weather:
            return
        retry = {"forecast": {}, "expected": {}}  # name -> {"key", "at"}
        errors: dict[str, str | None] = {"forecast": None, "expected": None}

        def due(name: str, key: str) -> bool:
            r = retry[name]
            return r.get("key") != key or time.time() >= r.get("at", 0)

        while self.leading:
            site, roofs = self.settings.get("site") or {}, self.settings.get("roofs") or []
            if has_location(site):
                key = plane_key(site, roofs)
                changed = False
                f = await asyncio.to_thread(_meta_get, self.db, "forecast")
                if (not f or f.get("key") != key or time.time() - f.get("fetched", 0) > 3600) and due("forecast", key):
                    changed = True
                    try:
                        await fetch_forecast(self.db, site, roofs, self.zone)
                        errors["forecast"], retry["forecast"] = None, {}
                    except Exception as exc:  # noqa: BLE001 - try again later
                        errors["forecast"], retry["forecast"] = _short_error(exc), {"key": key, "at": time.time() + 600}
                        log.warning("Wetterprognose nicht abrufbar: %s", _short_error(exc))
                e = await asyncio.to_thread(_meta_get, self.db, "expected_yield")
                if (not e or e.get("key") != key or time.time() - e.get("fetched", 0) > 30 * 86400) and due("expected", key):
                    changed = True
                    try:
                        await fetch_expected(self.db, site, roofs)
                        errors["expected"], retry["expected"] = None, {}
                    except Exception as exc:  # noqa: BLE001
                        # PVGIS rejects some places for good (sea, outside its maps): then only daily
                        client_error = isinstance(exc, NoPlanes) or (
                            isinstance(exc, httpx.HTTPStatusError) and 400 <= exc.response.status_code < 500 and exc.response.status_code != 429)
                        errors["expected"] = _short_error(exc)
                        retry["expected"] = {"key": key, "at": time.time() + (86400 if client_error else 600)}
                        log.warning("Ertragserwartung (PVGIS) nicht abrufbar: %s", _short_error(exc))
                if changed:
                    self.weather_status = {"last": time.time(), **errors}
                    # for every replica's UI
                    await asyncio.to_thread(_meta_put, self.db, "weather_status", self.weather_status)
            await asyncio.sleep(60)

    def _once_per_day(self, key: str, day: str) -> bool:
        """True for the first caller of the day across restarts and leader changes."""
        self.db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, '')", (key,))
        return self.db.execute("UPDATE meta SET value=? WHERE key=? AND value<>?", (day, key, day)).rowcount == 1

    async def _daily_loop(self) -> None:
        while self.leading:
            await asyncio.sleep(60)
            try:
                now = datetime.now(self.zone)
                day = now.date().isoformat()
                if now.weekday() == 6 and now.hour == 21 and now.minute >= 30 and await asyncio.to_thread(self._guarded, self._once_per_day, "notified:weekly_report", day):
                    await self._weekly_report(day)
                if now.hour == 3 and now.minute < 2:
                    await asyncio.to_thread(self._guarded, self.retention)
                soc = (self.live or {}).get("soc")
                if soc is not None and soc >= 100 and self.battery_full_day != day and await asyncio.to_thread(self._guarded, self._once_per_day, "notified:battery_full", day):
                    self.battery_full_day = day
                    storage = next((d for d in self.drivers if isinstance(d, SmaStorage)), None)
                    await self.event("info", "battery_full", f"Batterie ist voll ({now:%H:%M} Uhr)", storage.id if storage else None)
            except Exception:
                log.exception("Tagesaufgaben fehlgeschlagen")

    async def _weekly_report(self, sunday: str, force: bool = False) -> dict[str, str]:
        monday = (date.fromisoformat(sunday) - timedelta(days=6)).isoformat()
        w = await asyncio.to_thread(self.stats.week, monday)
        t = {**w["totals"], **w["kpi"], "pv_peak_w": w["peak_w"]}
        days = [(b["label"], (b.get("pv_wh") or 0) / 1000) for b in w["buckets"]]
        period = week_label(monday)
        text = (
            f"{period}: Erzeugung {de(t['pv_wh'] / 1000)} kWh, Verbrauch {de(t['load_wh'] / 1000)} kWh, "
            f"Netzbezug {de(t['import_wh'] / 1000)} kWh, Einspeisung {de(t['export_wh'] / 1000)} kWh, "
            f"Auto {de(t['ev_wh'] / 1000)} kWh. Autarkie {((t.get('autarky_rate') or 0) * 100):.0f} %."
        )
        html = report_html(period, t, w["finance"], self.config.public_url, days)
        message = ("weekly_report", f"Wochenbilanz {period}", text)
        results = await self.notifier.notify(*message, force=force, html=html, tag="Bericht")
        if not force:
            self.background(self.notifier.retry(results, *message, html=html, tag="Bericht"))
        return results

    def retention(self) -> dict[str, int]:
        r = self.settings.get("retention")
        out = {}
        if r.get("samples_days"):
            # at least a day: a part of a day must never round down to "delete everything"
            cutoff = int(time.time()) - max(1, int(r["samples_days"])) * 86400
            out["samples"] = self.db.execute("DELETE FROM samples WHERE ts < ?", (cutoff,)).rowcount
            self.db.execute("DELETE FROM inverter_samples WHERE ts < ?", (cutoff,))
            self.db.execute("DELETE FROM input_samples WHERE ts < ?", (cutoff,))
        # device channels are only for looking into recent behaviour: at most CHANNEL_DAYS,
        # also when the five-minute values are kept forever
        days = min(max(1, int(r.get("samples_days") or CHANNEL_DAYS)), CHANNEL_DAYS)
        self.db.execute("DELETE FROM channel_samples WHERE ts < ?", (int(time.time()) - days * 86400,))
        if r.get("events_days"):
            cutoff = int(time.time()) - max(1, int(r["events_days"])) * 86400
            out["events"] = self.db.execute("DELETE FROM events WHERE ts < ?", (cutoff,)).rowcount
        return out

    def _rows_of(self, day: str, where: str, source: str) -> bool:
        return self.db.one(f"SELECT 1 AS x FROM samples WHERE ts >= ? AND ts < ? AND {where} LIMIT 1", (*day_bounds(day, self.zone), source)) is not None

    def storage_report(self) -> dict[str, Any]:
        size = self.db.size_bytes()
        counts = {t: self.db.one(f"SELECT COUNT(*) AS n FROM {t}")["n"] for t in ("samples", "inverter_samples", "daily", "events", "ev_sessions", "prices")}
        days = self.db.one("SELECT COUNT(*) AS n FROM daily WHERE day IN (SELECT DISTINCT day FROM daily)")["n"] or 0
        sample_days = self.db.one("SELECT (MAX(ts) - MIN(ts)) / 86400.0 AS d FROM samples")["d"] or 0
        per_day = size / sample_days if sample_days and sample_days > 1 else None
        return {
            "db_bytes": size,
            "rows": counts,
            "days_with_data": days,
            "bytes_per_day": round(per_day) if per_day else None,
            "projected_bytes_per_year": round(per_day * 365) if per_day else 300 * 365 * 330,
        }

    def purge_source(self, source: str) -> dict[str, int]:
        out = {}
        self.stats._orientation = None
        with self.db.tx() as conn:
            # days that hold other values as well (the day of the change): their totals are summed
            # up anew from what stays
            mixed = [
                r["day"] for r in self.db.query("SELECT day FROM daily WHERE source IN ('mixed', 'partly_estimated')")
                if self._rows_of(r["day"], "source=?", source) and self._rows_of(r["day"], "source<>?", source)
            ]
            for table in ("samples", "inverter_samples", "input_samples", "daily", "inverter_daily", "input_daily", "events", "ev_sessions", "channel_samples"):
                out[table] = conn.execute(f"DELETE FROM {table} WHERE source=?", (source,)).rowcount
            for day in mixed:
                for table in ("daily", "inverter_daily", "input_daily"):
                    conn.execute(f"DELETE FROM {table} WHERE day=? AND source IN ('mixed', 'partly_estimated')", (day,))
                refresh_day(self.db, day, self.zone)
        return out


def _counted(before: Any, after: Any, seconds: float) -> float | None:
    """Energy between two readings of the wallbox's session counter; None when it is unknown or
    implausible (a new session started meanwhile, more than 22 kW)."""
    if not isinstance(before, (int, float)) or not isinstance(after, (int, float)):
        return None
    return after - before if 0 <= after - before <= 22_000 * seconds / 3600 * 1.1 else None


# an adapter's answer older than this does not count as "awake now": about three polls
# (the frontend uses the same window in vehicles.js, AWAKE_S)
VEHICLE_FRESH_S = 3 * HelioObd.MIN_INTERVAL_S


def _mark_vehicle_at_wallbox(vehicles: list[dict[str, Any]], wallbox: dict[str, Any] | None, now: float) -> None:
    """Sets `at_wallbox` on the car that is charging: the wallbox charges a car and exactly one
    adapter answers with its car awake (an adapter only answers in the home WLAN, and it sleeps
    while its car rests). This is a best guess, not a proof: with two awake cars Helio cannot
    tell which one charges, so neither is marked; a car without an adapter is never marked, and
    a car that is plugged in but not charging (full, paused) is not marked either. While the
    wallbox is not read (a test, or it is unreachable) no car is marked, nor is a car whose
    adapter last answered more than VEHICLE_FRESH_S ago."""
    charging = bool(wallbox and wallbox.get("charging"))
    awake = [v for v in vehicles if v.get("online") and v.get("car_awake") and now - (v.get("last_ok") or 0) < VEHICLE_FRESH_S]
    for v in vehicles:
        v["at_wallbox"] = charging and len(awake) == 1 and v is awake[0]
