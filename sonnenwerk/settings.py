"""Run-time settings, edited in the web UI and stored as JSON in the settings table.

Each top-level key has defaults; a stored value is merged over them, so a new option in a
later version shows up with its default without a migration.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from .config import Config
from .db import Database

SECRET_PATHS = (("notifications", "telegram", "token"), ("notifications", "discord", "webhook"))
MASK = "••••••"


def real_devices() -> list[dict[str, Any]]:
    # der Anlage, example network. SMA Modbus: port 502, unit 3.
    return [
        {"id": "sb30", "name": "Sunny Boy 3.0", "kind": "sma_inverter", "host": "192.0.2.10", "port": 502, "unit": 3, "enabled": True},
        {"id": "sb40", "name": "Sunny Boy 4.0", "kind": "sma_inverter", "host": "192.0.2.11", "port": 502, "unit": 3, "enabled": True},
        {"id": "sbs37", "name": "Sunny Boy Storage 3.7", "kind": "sma_storage", "host": "192.0.2.13", "port": 502, "unit": 3, "enabled": True},
        # IP of the Modbus TCP gateway still unknown: disabled until it is entered
        {"id": "wallbox", "name": "ABB Terra AC", "kind": "abb_terra_ac", "host": "", "port": 502, "unit": 1, "enabled": False},
    ]


def simulated_devices(host: str) -> list[dict[str, Any]]:
    devices = real_devices()
    for i, dev in enumerate(devices):
        dev["host"] = host
        dev["port"] = 1502 + i
        dev["enabled"] = True
    return devices


def defaults(config: Config) -> dict[str, Any]:
    return {
        "site": {"name": "der Anlage", "pv_kwp": 10.0},
        "devices": simulated_devices(config.simulator_host) if config.simulation else real_devices(),
        # where grid import/export come from: the storage inverter reads them from the
        # Sunny Home Manager over Speedwire and exposes them as Modbus registers 30865/30867
        "grid": {"source": "storage"},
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
                "daily_summary": False,
            },
        },
        "retention": {"samples_days": 0, "events_days": 730},
    }


def _merge(base: Any, override: Any) -> Any:
    if isinstance(base, dict) and isinstance(override, dict):
        out = dict(base)
        for key, value in override.items():
            out[key] = _merge(base.get(key), value) if key in base else value
        return out
    return copy.deepcopy(override) if override is not None else copy.deepcopy(base)


class Settings:
    def __init__(self, db: Database, config: Config):
        self.db = db
        self.config = config
        self._defaults = defaults(config)
        self._cache: dict[str, Any] | None = None
        self._listeners: list = []

    def on_change(self, callback) -> None:
        self._listeners.append(callback)

    def all(self) -> dict[str, Any]:
        if self._cache is None:
            stored = {r["key"]: json.loads(r["value"]) for r in self.db.query("SELECT key, value FROM settings")}
            merged = {}
            for key, default in self._defaults.items():
                merged[key] = _merge(default, stored[key]) if key in stored else copy.deepcopy(default)
            self._cache = merged
        return copy.deepcopy(self._cache)

    def get(self, key: str) -> Any:
        return self.all()[key]

    def set(self, key: str, value: Any) -> Any:
        if key not in self._defaults:
            raise KeyError(key)
        current = self.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            value = _unmask(_merge(current, value), current)
        self.db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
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
