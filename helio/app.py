"""FastAPI application: JSON API, live stream (SSE) and the built web UI."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import Body, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware

from . import __version__
from .auth import AuthMiddleware, build_router, login_required, session_expires_at, session_user
from .config import Config, load
from .controller import MODES
from .cluster import make_leader
from .db import open_database
from .modbus import set_write_guard
from .devices import DRIVER_LABELS, DRIVERS
from .engine import Engine
from .importer import ImportError_, run_import
from .notify import CHANNELS, RULE_LABELS
from .settings import Settings, defaults as settings_defaults
from .validation import Invalid, check_charging, check_setting
from .stats import parse_day, today
from .analysis import GeocodeBusy, _short_error, geocode
from .timeutil import day_bounds

log = logging.getLogger(__name__)
STATIC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "static"))
MAX_UPLOAD = 20 * 1024 * 1024


class ChargingUpdate(BaseModel):
    model_config = {"extra": "allow"}


class TestRequest(BaseModel):
    kind: str = "current"
    amps: float | None = None
    duration: int = 60


async def _refuse() -> None:
    from .cluster import NotLeader

    raise NotLeader("Helio wird beendet: kein Schreibzugriff")


def create_app(config: Config | None = None, start_engine: bool = True) -> FastAPI:
    config = config or load()
    if config.auth_mode == "oidc" and not config.oidc_enabled:
        raise SystemExit("AUTH_MODE=oidc, aber OIDC_CLIENT_ID oder OIDC_DISCOVERY_URL fehlt: Start abgebrochen")
    if config.auth_mode not in ("none", "oidc"):
        raise SystemExit(f"AUTH_MODE={config.auth_mode} unbekannt (none oder oidc)")
    db = open_database(config.db_path)
    if db.is_postgres and not os.environ.get("HELIO_CONTROL", "").strip():
        # several replicas: device writes only when explicitly switched on
        import dataclasses

        config = dataclasses.replace(config, control_enabled=False)
    settings = Settings(db, config)
    engine = Engine(config, db, settings)
    leader = make_leader(db)
    engine.publish_live = leader.clustered
    if leader.clustered:
        engine.lease_ok = leader.proven
        engine.lease_epoch = lambda: leader.epoch
        engine.lease_holder = lambda: leader.identity

    sim_task: asyncio.Task | None = None
    require_migration = db.is_postgres and os.environ.get("HELIO_REQUIRE_MIGRATION", "").lower() in {"1", "true", "yes"}
    migration_wait: set = set()  # non-empty while the leader waits for the migration

    def _migrated() -> bool:
        try:
            return db.one("SELECT 1 AS x FROM meta WHERE key='migrated'") is not None
        except Exception:  # noqa: BLE001
            return False

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal sim_task
        if config.simulation and config.sim_seed_days and not db.one("SELECT 1 AS x FROM samples LIMIT 1"):
            from .simulator.seed import seed

            await asyncio.to_thread(seed, db, config.sim_seed_days, engine.zone)
        if os.environ.get("HELIO_EMBEDDED_SIMULATOR", "").lower() in {"1", "true", "yes"}:
            from .simulator.server import run as run_sim

            sim_task = asyncio.create_task(run_sim("127.0.0.1", config.simulator_port))
            sim_task.add_done_callback(lambda t: t.cancelled() or t.exception() is None or log.error("Eingebauter Simulator beendet: %s", t.exception()))
            await asyncio.sleep(0.3)
        leader_task: asyncio.Task | None = None
        settings_task: asyncio.Task | None = None
        if require_migration and not await asyncio.to_thread(_migrated):
            migration_wait.add(True)
        if leader.clustered:
            # saves on other replicas: checked off the event loop (a slow database must not
            # stall it), listeners run on the loop (Engine._settings_changed)
            settings.background = True

            async def follow_settings() -> None:
                while True:
                    try:
                        await asyncio.to_thread(settings.refresh)
                    except Exception:  # noqa: BLE001
                        log.exception("Einstellungen nicht geprüft")
                    await asyncio.sleep(1.0)

            settings_task = asyncio.create_task(follow_settings(), name="settings")
        if start_engine:
            # only the proven leader writes to devices (no-op without Postgres)
            set_write_guard(leader.fence if leader.clustered else None)

            async def elected() -> None:
                await engine.stop_mirror()
                await engine.start()

            async def lost() -> None:
                await engine.abandon()
                if not leader._stop:  # shutting down: graceful() has stopped the mirror for good
                    engine.start_mirror()

            if leader.clustered:
                engine.start_mirror()
                # a leader loop that died: give the role to another replica
                engine.on_loop_failure = leader._step_down

            async def lead() -> None:
                # a Postgres database to be filled by the migration: nobody leads (and starts
                # an empty history) before the verified copy has landed
                warned = False
                while require_migration and not await asyncio.to_thread(_migrated):
                    if not warned:
                        log.error("HELIO_REQUIRE_MIGRATION: Datenbank noch nicht migriert, warte auf helio.migrate")
                        warned = True
                    await asyncio.sleep(10)
                migration_wait.clear()
                await leader.run(elected, lost)

            leader_task = asyncio.create_task(lead(), name="leader")
        yield
        if start_engine:
            # no new leadership from here on, restore the devices while still fenced, then
            # release the lock (cluster.LeaderElection.shutdown)
            async def graceful() -> None:
                if engine.leading:
                    await engine.stop()
                await engine.stop_mirror()

            await leader.shutdown(graceful)
            if leader_task is not None:
                leader_task.cancel()
                try:
                    await leader_task
                except (asyncio.CancelledError, Exception):
                    pass
            if settings_task is not None:
                settings_task.cancel()
            # in a cluster nothing may write any more, whatever is still running
            set_write_guard(_refuse if leader.clustered else None)
        if sim_task:
            sim_task.cancel()
        db.close()

    app = FastAPI(title="Helio", version=__version__, lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.state.engine = engine
    app.state.leader = leader
    app.state.db = db
    app.state.settings = settings
    app.state.config = config

    secret = config.secret_key
    if config.oidc_enabled and len(secret) < 32:
        raise RuntimeError("AUTH_MODE=oidc braucht SECRET_KEY mit mindestens 32 Zeichen")
    if not secret:
        if leader.clustered:
            log.warning("SECRET_KEY fehlt: jede Instanz erzeugt einen eigenen Schlüssel, Sitzungen gelten nur auf einer Instanz")
        secret = secrets.token_urlsafe(32)
    app.add_middleware(AuthMiddleware, config=config)
    app.add_middleware(
        SessionMiddleware, secret_key=secret, session_cookie="helio_session",
        https_only=config.oidc_enabled, same_site="lax", max_age=config.session_max_age,
    )

    @app.middleware("http")
    async def csrf_guard(request: Request, call_next):
        # every changing API call comes from the web UI with this header; a plain
        # cross-site form or fetch without CORS preflight cannot set it
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith("/api/"):
            if request.headers.get("x-helio") != "1":
                return JSONResponse({"detail": "Anfrage ohne Kennung der Web-Oberfläche abgelehnt"}, status_code=403)
        return await call_next(request)
    app.include_router(build_router(config))

    # --- health & live ------------------------------------------------------------------
    @app.get("/health")
    def health(request: Request):
        live = engine.live or {}
        age = time.time() - live["ts"] if live.get("ts") else None
        started = getattr(engine, "started_at", None)
        stale = age is not None and age > max(30.0, 3 * config.poll_interval)
        never = age is None and start_engine and started is not None and time.time() - started > 60
        body = {
            "status": "stale" if (stale or never) else "ok",
            "version": __version__,
            "schema_version": db.schema_version(),
            "simulation": config.simulation,
            "role": "leader" if engine.leading else "replica",
            "poll_age_s": round(age, 1) if age is not None else None,
            "devices_online": sum(1 for d in live.get("devices", []) if d["online"]),
            "devices": len(live.get("devices", [])),
        }
        if login_required(request, config) and not session_user(request, config):
            # public host without a session: status only, no version or device details
            body = {"status": body["status"]}
        return JSONResponse(body, status_code=503 if (stale or never) else 200)

    # Kubernetes probes: alive while the process answers; ready while the database answers
    # (a replica serves the UI even when the devices are unreachable)
    @app.get("/livez", include_in_schema=False)
    async def livez():  # on the event loop, not in the thread pool a hung database can fill
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    def readyz():
        ok = db.ping()
        if ok and migration_wait:
            return JSONResponse({"status": "waiting for migration"}, status_code=503)
        return JSONResponse({"status": "ok" if ok else "database"}, status_code=200 if ok else 503)

    @app.get("/api/live")
    def live():
        return engine.live or {}

    @app.get("/api/live/history")
    def live_history():
        return list(engine.history)

    @app.get("/api/live/stream")
    async def live_stream(request: Request):
        queue: asyncio.Queue = asyncio.Queue()
        engine.subscribers.add(queue)
        # a stream ends when the session does, and after an hour at most, so the browser
        # reconnects and the login is checked again (logout, group removal)
        deadline = time.time() + 3600
        if login_required(request, config):
            expires = session_expires_at(request, config)
            if expires is not None:
                deadline = min(deadline, expires)

        async def gen():
            try:
                if engine.live:
                    yield f"data: {json.dumps(engine.live)}\n\n"
                idle = 0
                while not engine.shutting_down and time.time() < deadline:
                    if await request.is_disconnected():
                        break
                    try:
                        snap = await asyncio.wait_for(queue.get(), timeout=1)
                        idle = 0
                        yield f"data: {json.dumps(snap)}\n\n"
                    except asyncio.TimeoutError:
                        idle += 1
                        if idle >= 15:
                            idle = 0
                            yield ": keepalive\n\n"
            finally:
                engine.subscribers.discard(queue)

        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # --- history ------------------------------------------------------------------------
    @app.get("/api/history/day")
    def history_day(date_: str | None = Query(None, alias="date")):
        try:
            return engine.stats.day(parse_day(date_, engine.zone))
        except ValueError:
            raise HTTPException(400, "Ungültiges Datum")

    @app.get("/api/history/month")
    def history_month(month: str | None = None):
        month = month or today(engine.zone)[:7]
        try:
            date.fromisoformat(month + "-01")
        except ValueError:
            raise HTTPException(400, "Ungültiger Monat")
        return engine.stats.month(month)

    @app.get("/api/history/year")
    def history_year(year: int | None = Query(None, ge=1971, le=2199)):
        return engine.stats.year(year or int(today(engine.zone)[:4]))

    @app.get("/api/history/total")
    def history_total():
        return engine.stats.total()

    @app.get("/api/roofs")
    def roofs():
        """PV inputs (MPPT) of all inverters with live values, today's energy and an
        orientation guess, plus the roof areas they are grouped into."""
        return roof_overview(engine, settings)

    # --- analysis -----------------------------------------------------------------------
    def _span(period: str, key: str | None) -> tuple[str, str, str]:
        """(first day, day after the last, grouping) of a period; 400 on a bad key."""
        try:
            if period == "month":
                key = key or today(engine.zone)[:7]
                y, m = map(int, key.split("-"))
                if not 1971 <= y <= 2199:
                    raise ValueError
                date(y, m, 1)
                return f"{y:04d}-{m:02d}-01", f"{y + (m == 12):04d}-{(m % 12) + 1:02d}-01", "day"
            if period == "year":
                y = int(key or today(engine.zone)[:4])
                if not 1971 <= y <= 2199:
                    raise ValueError
                return f"{y}-01-01", f"{y + 1}-01-01", "month"
            if period == "total":
                return "0000-01-01", "9999-12-31", "year"
        except ValueError:
            pass
        raise HTTPException(400, "Zeitraum: month, year oder total mit passendem Schlüssel")

    @app.get("/api/analysis/compare")
    def analysis_compare():
        return engine.analysis.compare()

    @app.get("/api/analysis/battery")
    def analysis_battery(period: str = "month", key: str | None = None):
        first, last, group = _span(period, key)
        # "total" in months: one bar per year says little while there are few years
        return engine.analysis.battery(first, last, "month" if period == "total" else group)

    @app.get("/api/analysis/consumption")
    def analysis_consumption(period: str = "month", key: str | None = None):
        first, last, _ = _span(period, key)
        return engine.analysis.consumption(first, last)

    @app.get("/api/forecast")
    def forecast():
        return engine.analysis.forecast()

    @app.get("/api/analysis/channels")
    def analysis_channels():
        return {"channels": engine.analysis.channels(), "devices": {d["id"]: d.get("name") or d["id"] for d in settings.get("devices") or []}}

    @app.get("/api/analysis/series")
    def analysis_series(device: str = Query(..., max_length=64), channels: str = Query(..., max_length=400), start: str | None = None, days: int = Query(1, ge=1, le=31)):
        names = [c for c in channels.split(",") if c][:6]
        try:
            first = parse_day(start, engine.zone)
            a = day_bounds(first, engine.zone)[0]
            b = day_bounds((date.fromisoformat(first) + timedelta(days=days)).isoformat(), engine.zone)[0]
        except (ValueError, OverflowError):
            raise HTTPException(400, "Ungültiges Datum")
        return {"device": device, "start": a, "end": b, "series": engine.analysis.channel_series(device, names, a, b)}

    @app.get("/api/geocode")
    async def geocode_place(request: Request, q: str = Query(..., min_length=2, max_length=80)):
        # it calls an outside service: only from Helio's own pages, not from any site a
        # browser on the LAN happens to open
        if request.headers.get("x-helio") != "1":
            raise HTTPException(403, "Nur aus Helio")
        try:
            return {"results": await geocode(q)}
        except GeocodeBusy:
            raise HTTPException(429, "Zu viele Suchen gleichzeitig")
        except Exception as exc:  # noqa: BLE001 - the service may be unreachable
            log.warning("Ortssuche nicht erreichbar: %s", _short_error(exc))
            raise HTTPException(502, "Ortssuche nicht erreichbar")

    @app.get("/api/export.csv")
    def export_csv(period: str = "month", key: str | None = None):
        """The figures of one period as CSV (German Excel: ';' and decimal comma)."""
        if period == "day":
            data = history_day(key)
            rows = [
                [_fmt_time(p["ts"], engine.zone), p["pv_w"], p["load_w"], p["import_w"], p["export_w"], p["bat_charge_w"], p["bat_discharge_w"], p["ev_w"], p["soc"]]
                for p in data["points"]
            ]
            head = ["Zeit", "Erzeugung W", "Verbrauch W", "Netzbezug W", "Einspeisung W", "Batterie laden W", "Batterie entladen W", "Auto W", "Ladezustand %"]
        else:
            if period == "month":
                data = history_month(key)
            elif period == "year":
                try:
                    data = history_year(int(key) if key else None)
                except ValueError:
                    raise HTTPException(400, "Ungültiges Jahr")
            elif period == "total":
                data = history_total()
            else:
                raise HTTPException(400, "Zeitraum: day, month, year oder total")
            head = ["Zeitraum", "Erzeugung kWh", "Verbrauch kWh", "Netzbezug kWh", "Einspeisung kWh", "Batterie geladen kWh", "Batterie entladen kWh", "Auto kWh", "Autarkie %"]
            rows = [
                [b["key"], *(round((b.get(f) or 0) / 1000, 3) for f in ("pv_wh", "load_wh", "import_wh", "export_wh", "bat_charge_wh", "bat_discharge_wh", "ev_wh")),
                 round(b["autarky_rate"] * 100, 1) if b.get("autarky_rate") is not None else None]
                for b in data["buckets"]
            ]
        out = io.StringIO()
        w = csv.writer(out, delimiter=";")
        w.writerow(head)
        for r in rows:
            w.writerow(["" if v is None else (str(v).replace(".", ",") if isinstance(v, float) else v) for v in r])
        name = f"helio-{period}-{data.get('key', 'gesamt')}.csv"
        return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/api/history/bounds")
    def history_bounds():
        return engine.stats.bounds()

    # --- charging -----------------------------------------------------------------------
    @app.get("/api/charging")
    def charging():
        conf = settings.get("charging")
        view = engine.control_view(conf)
        # results of a test on another charger (or the simulator) do not count here
        conf["fallback_verified"] = view["verified"]
        conf["timeout_safe"] = view["timeout_safe"]
        conf.pop("fallback_device", None)
        return {
            "settings": conf,
            "storage_control_supported": view["storage_control_supported"],
            "modes": MODES,
            "state": view["state"],
            "tests": view["tests"],
            "control_enabled": view["enabled"],
            # pausing and "Aus": after a passed test or with the owner's safety override
            "pause_allowed": view["pause_allowed"],
            "session": _session_public(engine.session),
        }

    @app.put("/api/charging")
    def charging_update(body: dict[str, Any] = Body(...)):
        if {"fallback_verified", "timeout_safe", "fallback_device"} & set(body):
            raise HTTPException(400, "Wird nur vom Rückfalltest gesetzt")

        def check(merged: dict[str, Any], current: dict[str, Any]) -> None:
            try:
                check_charging(merged, settings_defaults(config)["charging"])
            except Invalid as exc:
                raise HTTPException(400, str(exc))
            if float(merged["comm_timeout_s"]) < 3 * config.poll_interval:
                raise HTTPException(400, f"Timeout mindestens {3 * config.poll_interval:g} s (dreifaches Abfrageintervall)")
            if merged["mode"] == "off" and ("mode" in body or "safety_override" in body) and not engine.control_view(merged)["pause_allowed"]:
                raise HTTPException(409, "„Aus“ geht erst, wenn der Rückfalltest bestanden ist oder der Sicherheitsmodus bewusst aufgehoben wurde (sonst bliebe das Auto ohne App pausiert). Erst einen anderen Lademodus wählen.")
            if bool(merged.get("safety_override")) != bool(current.get("safety_override")):
                log.warning("Sicherheitsmodus der Ladesteuerung %s", "bewusst aufgehoben" if merged["safety_override"] else "wieder aktiv")

        # only the changed fields: another replica may have saved others a moment ago, and the
        # checks must see what will be stored
        # the leader writes the new target (and timeout) on its next round (engine._settings_changed)
        settings.set("charging", body, check)
        return charging()

    @app.post("/api/charging/test")
    async def charging_test(req: TestRequest):
        if req.kind not in ("current", "fallback"):
            raise HTTPException(400, "Test: current oder fallback")
        max_a = float(settings.get("charging")["max_a"])
        if req.kind == "current" and (req.amps is None or not 0 <= req.amps <= max_a):
            raise HTTPException(400, f"Strom 0 bis {max_a:g} A angeben (höchstens der eingestellte Maximalstrom)")
        conf = settings.get("charging")
        if req.kind == "current" and req.amps < float(conf["min_a"]) and not engine.control_view(conf)["pause_allowed"]:
            raise HTTPException(409, "Unter dem Mindeststrom (Pause) erst nach bestandenem Rückfalltest")
        try:
            # the test runs on the leader, wherever the request landed
            return await engine.command("charging_test", {"kind": req.kind, "amps": req.amps, "duration": req.duration})
        except RuntimeError as exc:
            raise HTTPException(409, str(exc))

    @app.get("/api/ev/sessions")
    def ev_sessions(limit: int = 50):
        rows = db.query("SELECT * FROM ev_sessions ORDER BY start_ts DESC LIMIT ?", (min(500, limit),))
        if engine.session and rows and rows[0]["id"] == engine.session["id"]:
            rows[0].update(_session_public(engine.session))
        return rows

    # --- events -------------------------------------------------------------------------
    @app.get("/api/events")
    def events(limit: int = 200, level: str | None = None):
        if level:
            return db.query("SELECT * FROM events WHERE level=? ORDER BY ts DESC LIMIT ?", (level, min(1000, limit)))
        return db.query("SELECT * FROM events ORDER BY ts DESC LIMIT ?", (min(1000, limit),))

    # --- settings -----------------------------------------------------------------------
    @app.get("/api/settings")
    def get_settings():
        return {
            "settings": settings.public(),
            "meta": {
                "simulation": config.simulation,
                "device_kinds": {k: DRIVER_LABELS[k] for k in DRIVERS},
                "channels": {name: cls.label for name, cls in CHANNELS.items()},
                "rules": RULE_LABELS,
                "smtp_configured": bool(config.smtp_host),
                "smtp_from": config.smtp_from,
                "auth": "oidc" if config.oidc_enabled else "none",
                "version": __version__,
                "price_status": engine.price_status,
            },
        }

    @app.put("/api/settings/{key}")
    def put_settings(key: str, body: Any = Body(None)):
        if key == "charging":
            raise HTTPException(400, "Ladeeinstellungen über /api/charging")
        defaults = settings_defaults(config)
        if key not in defaults:
            raise HTTPException(404, "Unbekannte Einstellung")
        try:
            check_setting(key, body, defaults, {d["id"] for d in settings.get("devices") or []})
        except Invalid as exc:
            raise HTTPException(400, str(exc))
        if key == "tariff":
            body = {**body, "user_set": True}
        try:
            settings.set(key, body)
        except KeyError:
            raise HTTPException(404, "Unbekannte Einstellung")
        return get_settings()

    @app.post("/api/notify/test")
    async def notify_test():
        results = await engine.notifier.notify("test", "Testnachricht", "Wenn du das liest, funktionieren die Benachrichtigungen von Helio.", force=True)
        if not results:
            hint = " (E-Mail braucht zusätzlich den SMTP-Server, der noch nicht eingerichtet ist)" if not config.smtp_host else ""
            raise HTTPException(400, "Kein Kanal vollständig eingerichtet und aktiviert" + hint)
        return results

    @app.post("/api/notify/weekly")
    async def notify_weekly():
        """The weekly report for the running week (Monday to today), right now."""
        today = datetime.now(engine.zone).date()
        sunday = (today + timedelta(days=6 - today.weekday())).isoformat()
        results = await engine._weekly_report(sunday, force=True)
        if not results:
            raise HTTPException(400, "Kein Kanal vollständig eingerichtet und aktiviert")
        return results

    # --- import -------------------------------------------------------------------------
    def _inverter_names() -> dict[str, str]:
        return {d["id"]: d.get("name") or d["id"] for d in settings.get("devices") if d.get("kind") in ("sma_inverter", "sma_hybrid", "sma_storage")}

    @app.post("/api/import/preview")
    async def import_preview(file: UploadFile = File(...)):
        content = await _read_upload(file)
        try:
            info = await asyncio.to_thread(run_import, db, content, file.filename or "upload.csv", engine.zone, False, _inverter_names())
        except ImportError_ as exc:
            raise HTTPException(400, str(exc))
        return info

    @app.post("/api/import/commit")
    async def import_commit(file: UploadFile = File(...)):
        content = await _read_upload(file)
        try:
            info = await asyncio.to_thread(run_import, db, content, file.filename or "upload.csv", engine.zone, True, _inverter_names(), engine._battery_wh())
        except ImportError_ as exc:
            raise HTTPException(400, str(exc))
        if info.get("already_imported"):
            raise HTTPException(409, "Diese Datei wurde bereits importiert")
        kinds = {"interval": "Messwerte", "day": "Tageswerte", "month": "Monatswerte"}
        await engine.event("info", "import", f"Import {file.filename}: {info.get('written', 0)} Zeilen ({kinds.get(info['kind'], info['kind'])})", notify=False, source="import")
        return info

    @app.get("/api/imports")
    def imports():
        return db.query("SELECT * FROM imports ORDER BY ts DESC")

    # --- system -------------------------------------------------------------------------
    @app.get("/api/system")
    def system():
        return {
            "storage": engine.storage_report(), "version": __version__, "simulation": config.simulation,
            "price_status": engine.price_status, "database": "postgres" if db.is_postgres else "sqlite",
            "instance": leader.info(),
        }

    @app.post("/api/system/purge-sim")
    def purge_sim():
        return engine.purge_source("sim")

    @app.post("/api/system/retention")
    def run_retention():
        return engine.retention()

    # --- web UI -------------------------------------------------------------------------
    if os.path.isdir(os.path.join(STATIC_DIR, "assets")):
        app.mount("/assets", StaticFiles(directory=os.path.join(STATIC_DIR, "assets")), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        if path.startswith("api/"):
            raise HTTPException(404)
        candidate = os.path.normpath(os.path.join(STATIC_DIR, path))
        if path and os.path.commonpath([candidate, STATIC_DIR]) == STATIC_DIR and os.path.isfile(candidate):
            return FileResponse(candidate)
        index = os.path.join(STATIC_DIR, "index.html")
        if os.path.isfile(index):
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        return JSONResponse({"detail": "Web-Oberfläche nicht gebaut (frontend/: npm run build)"}, status_code=404)

    return app


def _fmt_time(ts: int, zone) -> str:
    from datetime import datetime

    return datetime.fromtimestamp(ts, zone).strftime("%d.%m.%Y %H:%M")


def _session_public(s: dict[str, Any] | None) -> dict[str, Any] | None:
    if not s:
        return None
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in s.items() if not k.startswith("_")}


async def _read_upload(file: UploadFile) -> bytes:
    content = await file.read(MAX_UPLOAD + 1)
    if len(content) > MAX_UPLOAD:
        raise HTTPException(413, "Datei zu groß (max. 20 MB)")
    return content


INPUT_LETTERS = ("A", "B")


def _round(value, digits):
    return round(value, digits) if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value else None


def roof_overview(engine, settings) -> dict:
    live = engine.live or {}
    day = today(engine.zone)
    totals = engine.stats._input_totals("day = ?", (day,))
    guess = engine.stats.input_orientation()
    inputs = []
    for dev_id, inv in (live.get("inverters") or {}).items():
        v = inv.get("values") or {}
        for letter in INPUT_LETTERS:
            low = letter.lower()
            key = f"{dev_id}:{letter}"
            if f"dc_power_{low}_w" not in v and key not in totals:
                continue
            inputs.append({
                "id": key,
                "device": dev_id,
                "device_name": inv.get("name") or dev_id,
                "input": letter,
                "label": f"{inv.get('name') or dev_id} · Eingang {letter}",
                "online": bool(inv.get("online")),
                "power_w": v.get(f"dc_power_{low}_w"),
                "voltage_v": _round(v.get(f"dc_voltage_{low}_v"), 1),
                "current_a": _round(v.get(f"dc_current_{low}_a"), 2),
                "today_wh": totals.get(key),
                "suggestion": (guess.get(key) or {}).get("orientation"),
                "shift_h": (guess.get(key) or {}).get("shift_h"),
            })
    known = {i["id"]: i for i in inputs}
    configured = settings.get("roofs") or []
    if configured:
        areas = [dict(r) for r in configured]
        grouped = {inp for r in configured for inp in r["inputs"]}
        rest = [i for i in inputs if i["id"] not in grouped]
        for i in rest:
            areas.append({"id": "auto-" + i["id"].replace(":", "-").lower(), "name": i["label"], "inputs": [i["id"]], "auto": True})
    else:
        areas = [
            {"id": "auto-" + i["id"].replace(":", "-").lower(), "name": i["label"], "inputs": [i["id"]], "orientation": i["suggestion"], "auto": True}
            for i in inputs
        ]
    for a in areas:
        members = [known[k] for k in a["inputs"] if k in known]
        a["power_w"] = sum((m["power_w"] or 0) for m in members if m["online"]) if members else None
        a["today_wh"] = sum((totals.get(k) or 0) for k in a["inputs"])
        if not a.get("orientation"):
            seen = {m["suggestion"] for m in members if m["suggestion"]}
            a["suggestion"] = seen.pop() if len(seen) == 1 else None
    return {"inputs": inputs, "areas": areas, "configured": bool(configured), "flow": settings.get("flow")}

