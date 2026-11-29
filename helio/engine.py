"""The running core: polls the devices, keeps the live state, books energy, runs the
charging control, records events and sends notifications."""

from __future__ import annotations

import asyncio
import collections
import logging
import time
from datetime import datetime
from typing import Any

from .config import Config
from .controller import de, MODES, ChargeController
from .db import ENERGY_FIELDS, Database
from .devices import AbbTerraAC, Driver, SmaEnergyMeter, SmaHybrid, SmaInverter, SmaStorage, make_driver
from .energy import Accumulator
from .notify import Notifier
from .prices import fetch_prices, household_ct
from .settings import Settings
from .stats import Stats
from .timeutil import day_bounds, local_day, tz

log = logging.getLogger(__name__)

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
        # the five minutes not yet written count on every page (day, month, year, total)
        self.stats.live_extra = self.live_bucket
        self.live: dict[str, Any] = {}
        self.history: collections.deque = collections.deque(maxlen=int(6 * 3600 / max(1.0, config.poll_interval)))
        self.subscribers: set[asyncio.Queue] = set()
        self.fail_counts: dict[str, int] = {}
        self.offline_reported: set[str] = set()
        self.last_status: dict[str, str] = {}
        self.session: dict[str, Any] | None = None
        self.was_plugged: bool | None = None
        self.was_charging = False
        self.battery_full_day: str | None = None
        self.tasks: list[asyncio.Task] = []
        self.price_status: dict[str, Any] = {"last": None, "error": None, "count": 0}
        self._rebuild = True
        self._built_conf: dict[str, Any] = {}
        settings.on_change(self._settings_changed)

    # --- lifecycle ----------------------------------------------------------------------
    def _settings_changed(self, key: str) -> None:
        if key == "devices":
            self._rebuild = True

    def _fallback_result(self, result: dict[str, Any]) -> None:
        """Result of the fallback test: fallback_verified and timeout_safe (bool), valid for the
        charger in fallback_device only."""
        values: dict[str, Any] = {k: bool(result.get(k)) for k in ("fallback_verified", "timeout_safe")}
        values["fallback_device"] = str(result.get("fallback_device") or "")
        self.settings.set("charging", values)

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
                self.settings.set("charging", {"fallback_verified": False, "timeout_safe": None})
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
        self.started_at = time.time()
        self._resume_session()
        self.tasks = [
            asyncio.create_task(self._poll_loop(), name="poll"),
            asyncio.create_task(self._price_loop(), name="prices"),
            asyncio.create_task(self._daily_loop(), name="daily"),
        ]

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

    async def stop(self) -> None:
        if self.drivers:
            try:
                await self.event("info", "system", "Helio beendet", notify=False)
            except Exception:  # noqa: BLE001 - shutting down regardless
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
        self.accumulator.flush()
        for d in self.drivers:
            d.close()

    # --- events -------------------------------------------------------------------------
    async def event(self, level: str, category: str, message: str, device: str | None = None, notify: bool = True, source: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO events (ts, level, category, device, message, source) VALUES (?,?,?,?,?,?)",
            (int(time.time()), level, category, device, message, source or self.source),
        )
        log.info("Ereignis [%s] %s: %s", level, category, message)
        rule = EVENT_RULES.get(category)
        if notify and rule:
            subject = message if len(message) < 70 else message[:67] + "…"
            self.background(self.notifier.notify(rule, subject, message))

    def background(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        return task

    # --- polling ------------------------------------------------------------------------
    async def _poll_loop(self) -> None:
        while True:
            started = time.monotonic()
            try:
                await self.poll_once()
            except Exception:
                log.exception("Abfrage fehlgeschlagen")
            await asyncio.sleep(max(0.5, self.config.poll_interval - (time.monotonic() - started)))

    async def poll_once(self, now: float | None = None) -> dict[str, Any]:
        if self._rebuild and not self.controller.test_running():
            # never swap drivers under a running test (it holds its own wallbox object)
            await self._build_drivers()
        now = time.time() if now is None else now
        silenced = now < self.controller.silence_wallbox_until or self.controller.state.test is not None
        active = [d for d in self.drivers if not (silenced and isinstance(d, AbbTerraAC))]
        await asyncio.gather(*(d.update() for d in active))
        snap = self._snapshot(now)
        # the control loop runs first and on its own: bookkeeping errors (database, events)
        # must never stop it
        await self.controller.tick(snap, now)
        snap["control"] = self.controller.state.as_dict()
        for step in (self._device_events, lambda: self._book(snap, now), lambda: self._ev_tracking(snap, now)):
            try:
                await step()
            except Exception:
                log.exception("Verbuchen fehlgeschlagen")
        try:
            snap["today"] = self.today_totals()
        except Exception:
            log.exception("Tageswerte nicht lesbar")
            snap["today"] = {}
        self.live = snap
        self.history.append({k: snap[k] for k in ("ts", "pv_w", "load_w", "import_w", "export_w", "bat_charge_w", "bat_discharge_w", "ev_w", "soc")})
        for q in list(self.subscribers):
            if q.qsize() < 5:
                q.put_nowait(snap)
        return snap

    def _gap_tracked(self) -> bool:
        return self.accumulator.gaps is not None and bool(
            self.db.one("SELECT 1 AS x FROM meta WHERE key=?", (f"last_point:{self.source}",))
        )

    def _battery_wh(self) -> float | None:
        kwh = (self.settings.get("site") or {}).get("battery_kwh")
        return float(kwh) * 1000 if kwh else None

    async def _book(self, snap: dict[str, Any], now: float) -> None:
        if snap["has_data"]:
            self.accumulator.add(now, snap)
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
        for d in self.drivers:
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
            "counters": counters,
            "devices": [d.state.as_dict() for d in self.drivers],
            **self._price(now),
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
        b = self.accumulator.bucket
        if b is None:
            return None
        day = local_day(b.start, self.zone)
        row = self.db.one("SELECT source FROM daily WHERE day=?", (day,))
        if row and row["source"] in ("import", "import_month"):
            return None
        e = {f: 0.0 for f in ENERGY_FIELDS}
        e["pv_wh"] = sum(b.inv_integrated.values()) if b.inv_integrated else b.integrated.get("pv_w", 0.0)
        for f, k in (("import_wh", "import_w"), ("export_wh", "export_w"), ("bat_charge_wh", "bat_charge_w"),
                     ("bat_discharge_wh", "bat_discharge_w"), ("ev_wh", "ev_w"), ("load_wh", "load_w")):
            e[f] = b.integrated.get(k, 0.0)
        return day, e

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
            online = sum(1 for d in self.drivers if d.state.online)
            msg = f"Helio gestartet, {online} von {len(self.drivers)} Geräten erreichbar"
            # with stored counters the gap gets its own event once it is estimated
            gap = None if self._gap_tracked() else self._recording_gap()
            if gap:
                msg += f". Keine Aufzeichnung von {gap[0]} bis {gap[1]}"
            await self.event("info", "system", msg, notify=False)
        for d in self.drivers:
            st = d.state
            if st.online:
                self.fail_counts[d.id] = 0
                if d.id in self.offline_reported:
                    self.offline_reported.discard(d.id)
                    await self.event("info", "device_offline", f"{d.name} ist wieder erreichbar", d.id)
                status = st.values.get("status")
                if status and self.last_status.get(d.id) not in (None, status) and status in ("Fehler", "Warnung"):
                    await self.event("error" if status == "Fehler" else "warning", "device_error", f"{d.name}: Zustand {status}", d.id)
                if isinstance(d, AbbTerraAC) and st.values.get("error_code"):
                    if self.last_status.get(d.id + ":err") != str(st.values["error_code"]):
                        await self.event("error", "device_error", f"{d.name}: Fehlercode {st.values['error_code']}", d.id)
                    self.last_status[d.id + ":err"] = str(st.values["error_code"])
                if status:
                    self.last_status[d.id] = status
            else:
                self.fail_counts[d.id] = self.fail_counts.get(d.id, 0) + 1
                if self.fail_counts[d.id] == OFFLINE_AFTER and d.id not in self.offline_reported:
                    self.offline_reported.add(d.id)
                    await self.event("warning", "device_offline", f"{d.name} ist nicht erreichbar ({st.last_error})", d.id)

    # --- charging sessions --------------------------------------------------------------
    def _resume_session(self) -> None:
        row = self.db.one("SELECT * FROM ev_sessions WHERE end_ts IS NULL ORDER BY id DESC LIMIT 1")
        if row:
            self.session = dict(row) | {"_last": None}

    async def _ev_tracking(self, snap: dict[str, Any], now: float) -> None:
        wb = snap.get("wallbox")
        if wb is None:
            return
        plugged, charging = bool(wb.get("plugged")), bool(wb.get("charging"))
        mode = self.settings.get("charging")["mode"]
        if plugged and self.session is None:
            cur = self.db.execute(
                "INSERT INTO ev_sessions (start_ts, mode, source) VALUES (?,?,?)", (int(now), mode, self.source)
            )
            self.session = {"id": cur.lastrowid, "start_ts": int(now), "energy_wh": 0.0, "pv_wh": 0.0, "bat_wh": 0.0, "max_power_w": 0.0, "cost_eur": 0.0, "_last": None}
        if self.session is not None:
            s = self.session
            if s.get("_last") is not None:
                dt = min(now - s["_last"], 30.0)
                e = snap["ev_w"] * dt / 3600
                house = snap["house_w"]
                pv_share = max(0.0, min(snap["ev_w"], snap["pv_w"] - house))
                bat_share = max(0.0, min(snap["ev_w"] - pv_share, snap["bat_discharge_w"]))
                s["energy_wh"] += e
                s["pv_wh"] += pv_share * dt / 3600
                s["bat_wh"] += bat_share * dt / 3600
                grid_wh = max(0.0, e - (pv_share + bat_share) * dt / 3600)
                feed = self.settings.get("tariff")["feedin_ct"] / 100
                s["cost_eur"] = (s.get("cost_eur") or 0.0) + grid_wh / 1000 * snap["price_ct"] / 100 + (pv_share + bat_share) * dt / 3600 / 1000 * feed
            s["_last"] = now
            s["max_power_w"] = max(s.get("max_power_w") or 0.0, snap["ev_w"])
            if charging and not self.was_charging:
                await self.event("info", "charge_start", f"Auto lädt mit {de(snap['ev_w'] / 1000)} kW (Modus {MODES.get(mode, mode)})", "wallbox")
            if not plugged:
                self._finish_session(now)
                share = (s["pv_wh"] + s["bat_wh"]) / s["energy_wh"] * 100 if s["energy_wh"] > 0 else 0
                if s["energy_wh"] > 50:
                    await self.event(
                        "info", "charge_end",
                        f"Ladevorgang beendet: {de(s['energy_wh'] / 1000)} kWh geladen, {share:.0f} % aus PV und Batterie, ca. {de(s['cost_eur'], 2)} €",
                        "wallbox",
                    )
            elif int(now) % 60 < self.config.poll_interval:
                self._save_session()
        self.was_plugged, self.was_charging = plugged, charging

    def _save_session(self) -> None:
        s = self.session
        if s:
            self.db.execute(
                "UPDATE ev_sessions SET energy_wh=?, pv_wh=?, bat_wh=?, max_power_w=?, cost_eur=? WHERE id=?",
                (round(s["energy_wh"], 1), round(s["pv_wh"], 1), round(s["bat_wh"], 1), s["max_power_w"], round(s.get("cost_eur") or 0, 2), s["id"]),
            )

    def _finish_session(self, now: float) -> None:
        self._save_session()
        self.db.execute("UPDATE ev_sessions SET end_ts=? WHERE id=?", (int(now), self.session["id"]))
        self.session = None

    # --- background ---------------------------------------------------------------------
    async def _price_loop(self) -> None:
        if not self.config.fetch_prices:
            return
        while True:
            try:
                n = await fetch_prices(self.db, self.config.price_api_url, self.zone)
                self.price_status = {"last": time.time(), "error": None, "count": n}
            except Exception as exc:
                self.price_status = {"last": time.time(), "error": str(exc), "count": 0}
                log.warning("Strompreise nicht abrufbar: %s", exc)
            await asyncio.sleep(3600)

    async def _daily_loop(self) -> None:
        sent_for = None
        while True:
            await asyncio.sleep(60)
            try:
                now = datetime.now(self.zone)
                day = now.date().isoformat()
                if now.hour == 21 and now.minute >= 30 and sent_for != day:
                    sent_for = day
                    await self._daily_summary(day)
                if now.hour == 3 and now.minute < 2:
                    self.retention()
                soc = (self.live or {}).get("soc")
                if soc is not None and soc >= 100 and self.battery_full_day != day:
                    self.battery_full_day = day
                    storage = next((d for d in self.drivers if isinstance(d, SmaStorage)), None)
                    await self.event("info", "battery_full", f"Batterie ist voll ({now:%H:%M} Uhr)", storage.id if storage else None)
            except Exception:
                log.exception("Tagesaufgaben fehlgeschlagen")

    async def _daily_summary(self, day: str) -> None:
        t = self.today_totals()
        text = (
            f"Erzeugung {de(t['pv_wh'] / 1000)} kWh, Verbrauch {de(t['load_wh'] / 1000)} kWh, "
            f"Netzbezug {de(t['import_wh'] / 1000)} kWh, Einspeisung {de(t['export_wh'] / 1000)} kWh, "
            f"Auto {de(t['ev_wh'] / 1000)} kWh. Autarkie {((t.get('autarky_rate') or 0) * 100):.0f} %."
        )
        await self.notifier.notify("daily_summary", f"Tagesbilanz {day}", text)

    def retention(self) -> dict[str, int]:
        r = self.settings.get("retention")
        out = {}
        if r.get("samples_days"):
            cutoff = int(time.time()) - int(r["samples_days"]) * 86400
            out["samples"] = self.db.execute("DELETE FROM samples WHERE ts < ?", (cutoff,)).rowcount
            self.db.execute("DELETE FROM inverter_samples WHERE ts < ?", (cutoff,))
            self.db.execute("DELETE FROM input_samples WHERE ts < ?", (cutoff,))
        if r.get("events_days"):
            cutoff = int(time.time()) - int(r["events_days"]) * 86400
            out["events"] = self.db.execute("DELETE FROM events WHERE ts < ?", (cutoff,)).rowcount
        return out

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
            for table in ("samples", "inverter_samples", "input_samples", "daily", "inverter_daily", "input_daily", "events", "ev_sessions"):
                out[table] = conn.execute(f"DELETE FROM {table} WHERE source=?", (source,)).rowcount
        return out
