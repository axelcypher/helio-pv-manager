"""Run-time settings, edited in the web UI and stored as JSON in the settings table.

Each top-level key has defaults; a stored value is merged over them, so a new option in a
later version shows up with its default without a migration.
"""

from __future__ import annotations

import copy
import json
import os
import threading
import time
import uuid
from typing import Any, Callable

from .config import Config
from .db import Database

SECRET_PATHS = (("notifications", "telegram", "token"), ("notifications", "discord", "webhook"))
MASK = "••••••"


def blocked_hosts() -> frozenset[str]:
    """Hosts the app must never poll or write, from HELIO_BLOCKED_HOSTS (comma-separated),
    e.g. a battery's own web interface on a port a device kind would otherwise try."""
    return frozenset(h.strip() for h in os.environ.get("HELIO_BLOCKED_HOSTS", "").split(",") if h.strip())


def blocked_host(host: Any) -> bool:
    return isinstance(host, str) and bool(host.strip()) and host.strip() in blocked_hosts()


def default_devices() -> list[dict[str, Any]]:
    """Starting list for a new installation: one entry per kind most sites have, without
    addresses and switched off; the owner fills in the addresses under Einstellungen → Geräte."""
    return [
        {"id": "inverter", "name": "Wechselrichter", "kind": "sma_inverter", "host": "", "port": 502, "unit": 3, "function": 4, "transport": "tcp", "grid_meter": True, "enabled": False, "allow_writes": False},
        {"id": "wallbox", "name": "Wallbox", "kind": "abb_terra_ac", "host": "", "port": 8080, "unit": 1, "function": 3, "transport": "rtu_over_tcp", "register_map": "abb_v1.7", "enabled": False, "allow_writes": False},
        # vehicle adapter helio-obd: state of charge over HTTP, read-only
        {"id": "car", "name": "Auto", "kind": "helio_obd", "host": "", "port": 8080, "enabled": False, "allow_writes": False},
    ]


def simulated_devices(host: str, base_port: int = 1502) -> list[dict[str, Any]]:
    """The devices of the built-in simulator (helio/simulator), in the order of its ports:
    two PV inverters, a hybrid inverter with battery and the wallbox (RTU over TCP)."""
    devices = [
        {"id": "sb30", "name": "Sunny Boy 3.0", "kind": "sma_inverter", "grid_meter": True},
        {"id": "sb40", "name": "Sunny Boy 4.0", "kind": "sma_inverter", "grid_meter": True},
        {"id": "stp80", "name": "Sunny Tripower 8.0 SE", "kind": "sma_hybrid", "grid_meter": True},
        {"id": "wallbox", "name": "ABB Terra AC 11", "kind": "abb_terra_ac", "unit": 1, "function": 3, "transport": "rtu_over_tcp", "register_map": "abb_v1.7"},
    ]
    for i, dev in enumerate(devices):
        dev.setdefault("unit", 3)
        dev.setdefault("function", 4)
        dev.setdefault("transport", "tcp")
        dev.update(host=host, port=base_port + i, enabled=True, allow_writes=True)
    return devices


def defaults(config: Config) -> dict[str, Any]:
    return {
        # co2: g CO2 per kWh grid electricity avoided by own generation (UBA, German mix 2023)
        # lat/lon: postcode precision is enough for weather and expected yield (PVGIS, Open-Meteo);
        # empty = no forecast and no expected yield until the owner sets the location
        "site": {"name": "", "pv_kwp": 10.0, "battery_kwh": 0.0, "commissioned": "", "co2_g_per_kwh": 380, "lat": None, "lon": None},
        # named roof areas, each a list of PV inputs ("<device>:A" / "<device>:B"); empty =
        # one area per input until the owner groups them (the app suggests the orientation)
        "roofs": [],
        # energy flow on the overview: "icons" (default symbols) or "house" (isometric tiles);
        # each building carries one tile, roofs point at a building by its id
        "flow": {
            "view": "icons",
            "buildings": [
                {"id": "haus", "name": "Haus", "tile": "modul"},
            ],
        },
        "devices": simulated_devices(config.simulator_host, config.simulator_port) if config.simulation else default_devices(),
        # grid import/export: first device with grid values, in this order: inverters with
        # grid_meter (relayed SHM values), sma_energy_meter (Speedwire), storage inverter
        "grid": {"source": "auto"},
        "tariff": {
            # dynamic: day-ahead price from energy-charts.info (no API key) plus surcharges, VAT;
            # fixed: a price per kWh entered by hand. Defaults are estimates until set.
            "import_mode": "dynamic",
            "import_ct": 35.0,
            "dynamic_surcharge_ct": 17.0,
            "vat_percent": 19.0,
            "feedin_ct": 7.94,
            "monthly_base_eur": 0.0,
            "user_set": False,
        },
        "charging": {
            "mode": "pv",  # off | pv | minpv | now
            "phases": 3,
            "min_a": 6,
            "max_a": 16,
            "voltage": 230,
            "battery_for_car": False,
            "battery_min_soc": 50,
            "battery_priority_soc": 80,
            "bat_max_charge_w": 3700,
            "bat_max_discharge_w": 3700,
            "start_delay_s": 120,
            "stop_delay_s": 300,
            # failsafe: the current the wallbox should use without the app ("wie bisher")
            "fallback_a": 16,
            # ABB register 4106h, seconds without communication after which the charger
            # considers the link lost (10..65535)
            "comm_timeout_s": 120,
            "heartbeat_s": 30,
            # keep the battery from discharging into the car via the SMA external setpoint
            # (40151/40149); off by default on real devices until tested (Option B)
            "storage_control": config.simulation,
            # set by the fallback test in the UI: the charger charges again after the
            # communication timeout from a pause. Until then the app never pauses.
            "fallback_verified": False,
            # set by the same test: the charger keeps charging after the timeout (None =
            # not tested). Until True the app writes the longest timeout (65535 s).
            "timeout_safe": None,
            # the charger both results belong to (host:port/unit/transport/map); on another
            # charger, the simulator included, they do not count
            "fallback_device": "",
            # the owner's deliberate override of the safety mode: pausing and "Aus" without a
            # passed fallback test. A crash during a pause then leaves the car paused until
            # Helio runs again (a normal stop still writes the fallback current).
            "safety_override": False,
            # the car's state of charge from the helio-obd adapter (controller.car_rule):
            # pause once the car reached this (100 = no limit) ...
            "car_target_soc": 100,
            # ... and charge with the highest current below this, in every mode but "Aus" (0 = off)
            "car_min_soc": 0,
        },
        "notifications": {
            "email": {"enabled": False, "to": []},
            "discord": {"enabled": False, "webhook": ""},
            "telegram": {"enabled": False, "token": "", "chat_id": ""},
            "rules": {
                "charge_start": False,
                "charge_end": True,
                "battery_full": False,
                "device_offline": True,
                "device_error": True,
                "control_fallback": True,
                "weekly_report": True,
            },
        },
        "retention": {"samples_days": 0, "events_days": 730},
    }


# stored apart in simulation: the simulator addresses and the charging settings (with the
# simulator's test results and storage_control) never leak into the live operation
SIM_APART = ("devices", "charging")


def _known(value: Any, default: Any) -> Any:
    if isinstance(value, dict) and isinstance(default, dict) and default:
        return {k: _known(v, default[k]) for k, v in value.items() if k in default}
    return value


def _merge(base: Any, override: Any) -> Any:
    if isinstance(base, dict) and isinstance(override, dict):
        out = dict(base)
        for key, value in override.items():
            out[key] = None if value is None else (_merge(base.get(key), value) if key in base else value)
        return out
    return copy.deepcopy(override) if override is not None else copy.deepcopy(base)


class Settings:
    def __init__(self, db: Database, config: Config):
        self.db = db
        self.config = config
        self._defaults = defaults(config)
        self._cache: dict[str, Any] | None = None
        self._listeners: list = []
        # other replicas change settings too: every save bumps settings_version, and the
        # cache is checked against it at most once a second
        self._version: str | None = None
        self._checked = 0.0
        # a cluster checks for saves on other replicas in a background thread (app.py)
        self.background = False
        # requests read settings from worker threads: one reload (and one round of listeners)
        self._reload_lock = threading.RLock()

    def _db_key(self, key: str) -> str:
        """The simulated device list is stored apart, so switching off the simulation brings
        back the real devices instead of the simulator addresses."""
        return f"{key}@sim" if key in SIM_APART and self.config.simulation else key

    def on_change(self, callback) -> None:
        self._listeners.append(callback)

    def _stored_version(self) -> str:
        row = self.db.one("SELECT value FROM meta WHERE key='settings_version'")
        return row["value"] if row else "0"

    def refresh(self) -> None:
        """The background check (app, cluster): a reload when another replica saved."""
        if self._cache is None:
            self.all()
        self._check_remote(force=True)

    def _check_remote(self, force: bool = False) -> None:
        """Reload when another replica saved; listeners hear about every changed key."""
        if self.background and not force:
            return  # checked by the app off the request and event-loop threads
        now = time.monotonic()
        if self._cache is None or now - self._checked < 1.0:
            return
        if not self._reload_lock.acquire(blocking=False):
            return  # another thread is checking; serve the cached settings
        try:
            self._check_remote_locked(now)
        finally:
            self._reload_lock.release()

    def _check_remote_locked(self, now: float) -> None:
        if self._cache is None or now - self._checked < 1.0:
            return
        self._checked = now
        try:
            version = self._stored_version()
        except Exception:  # noqa: BLE001 - keep serving the cached settings
            return
        if version == self._version:
            return
        old = self._cache
        self._cache = None
        new = self.all()
        for key in new:
            if old.get(key) != new.get(key):
                for callback in self._listeners:
                    callback(key)

    def all(self) -> dict[str, Any]:
        self._check_remote()
        if self._cache is None:
            self._version = self._stored_version()
            self._checked = time.monotonic()
            rows = {r["key"]: json.loads(r["value"]) for r in self.db.query("SELECT key, value FROM settings")}
            stored = {k: v for k, v in rows.items() if k not in SIM_APART and not k.endswith("@sim")}
            for key in SIM_APART:
                if self._db_key(key) in rows:
                    stored[key] = rows[self._db_key(key)]
            merged = {}
            for key, default in self._defaults.items():
                value = stored.get(key)
                # keys an update removed from the defaults are dropped, so they cannot
                # block later saves ("unbekannte Einstellung")
                value = _known(value, default)
                merged[key] = _merge(default, value) if key in stored else copy.deepcopy(default)
            for dev in merged.get("devices") or []:
                if blocked_host(dev.get("host")):
                    # a saved entry may point at a host that is blocked now
                    dev.update(host="", enabled=False, allow_writes=False)
            self._cache = merged
        return copy.deepcopy(self._cache)

    def get(self, key: str) -> Any:
        return self.all()[key]

    def set(self, key: str, value: Any, check: Callable[[Any, Any], None] | None = None) -> Any:
        """check(merged, current) runs inside the write lock and refuses by raising."""
        if key not in self._defaults:
            raise KeyError(key)
        with self.db.tx() as conn:
            # merge onto what is stored now, inside the write lock: two partial saves on
            # different replicas at the same time both take effect
            self._cache = None
            current = self.get(key)
            if isinstance(value, dict) and isinstance(current, dict):
                value = _unmask(_merge(current, value), current)
            if check is not None:
                check(value, current)
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self._db_key(key), json.dumps(value)),
            )
            # a fresh value, never a counter: a save rolled back by an outer transaction (a
            # replaced leader) leaves this replica with a version no commit can repeat, so the
            # next check sees the stored one differ and reloads
            version = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('settings_version', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (version,),
            )
        self._cache = None
        for callback in self._listeners:
            callback(key)
        return self.get(key)

    def public(self) -> dict[str, Any]:
        """Settings for the UI, with secrets masked."""
        data = self.all()
        for path in SECRET_PATHS:
            node = data
            for part in path[:-1]:
                node = node.get(part, {})
            if node.get(path[-1]):
                node[path[-1]] = MASK
        return data


def _unmask(new: Any, old: Any) -> Any:
    """A masked secret sent back by the UI keeps the stored value."""
    if isinstance(new, dict):
        return {k: _unmask(v, old.get(k) if isinstance(old, dict) else None) for k, v in new.items()}
    if new == MASK:
        return old
    return new
