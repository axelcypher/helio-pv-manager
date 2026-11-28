"""Checks for settings sent by the UI. A wrong type must never reach the control loop."""

from __future__ import annotations

import re
from typing import Any

from .devices import DRIVERS
from .modbus import TRANSPORTS


MASK = "••••••"  # a secret sent back masked by the UI (settings.MASK)


class Invalid(ValueError):
    pass


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def check_shape(value: Any, default: Any, path: str) -> None:
    """Same structure and types as the defaults; unknown keys are rejected."""
    if default is None:
        # a tri-state value (untested / yes / no), e.g. charging.timeout_safe
        if value is not None and not isinstance(value, bool):
            raise Invalid(f"{path}: ja/nein erwartet")
    elif isinstance(default, dict):
        if not isinstance(value, dict):
            raise Invalid(f"{path}: Objekt erwartet")
        for key, sub in value.items():
            if key not in default:
                raise Invalid(f"{path}.{key}: unbekannte Einstellung")
            check_shape(sub, default[key], f"{path}.{key}")
    elif isinstance(default, bool):
        if not isinstance(value, bool):
            raise Invalid(f"{path}: ja/nein erwartet")
    elif _is_number(default):
        if not _is_number(value) or value != value:  # NaN
            raise Invalid(f"{path}: Zahl erwartet")
    elif isinstance(default, str):
        if not isinstance(value, str) or len(value) > 2000:
            raise Invalid(f"{path}: Text erwartet")
    elif isinstance(default, list):
        if not isinstance(value, list) or len(value) > 50:
            raise Invalid(f"{path}: Liste erwartet")


def _range(conf: dict[str, Any], key: str, lo: float, hi: float, label: str) -> None:
    if not lo <= float(conf[key]) <= hi:
        raise Invalid(f"{label}: {lo:g} bis {hi:g}")


def check_charging(merged: dict[str, Any], defaults: dict[str, Any]) -> None:
    check_shape(merged, defaults, "charging")
    if merged["mode"] not in ("off", "pv", "minpv", "now"):
        raise Invalid("Unbekannter Modus")
    if not (6 <= float(merged["min_a"]) <= float(merged["max_a"]) <= 32):
        raise Invalid("Ströme müssen 6 ≤ Min ≤ Max ≤ 32 A erfüllen")
    if not (6 <= float(merged["fallback_a"]) <= 32):
        raise Invalid("Rückfallstrom: 6 bis 32 A (darunter wäre es eine Pause)")
    if merged["phases"] not in (1, 3) or isinstance(merged["phases"], bool) or not float(merged["phases"]).is_integer():
        raise Invalid("Phasen: 1 oder 3")
    _range(merged, "voltage", 180, 260, "Spannung")
    _range(merged, "comm_timeout_s", 10, 65535, "Timeout")
    _range(merged, "heartbeat_s", 5, max(5, float(merged["comm_timeout_s"]) / 2), "Heartbeat (höchstens halber Timeout)")
    _range(merged, "start_delay_s", 0, 3600, "Startverzögerung")
    _range(merged, "stop_delay_s", 0, 3600, "Stoppverzögerung")
    _range(merged, "battery_min_soc", 0, 100, "Batterie-Untergrenze")
    _range(merged, "battery_priority_soc", 0, 100, "Batterie-Vorrang")
    _range(merged, "bat_max_charge_w", 0, 20000, "Max. Ladeleistung Batterie")
    _range(merged, "bat_max_discharge_w", 0, 20000, "Max. Entladeleistung Batterie")


_ID = re.compile(r"^[a-z0-9_-]{1,32}$")
_HOST = re.compile(r"^[A-Za-z0-9.-]{0,253}$")


def check_devices(devices: Any) -> None:
    if not isinstance(devices, list) or len(devices) > 20:
        raise Invalid("Liste von Geräten erwartet")
    ids: set[str] = set()
    for dev in devices:
        if not isinstance(dev, dict):
            raise Invalid("Jedes Gerät muss ein Objekt sein")
        if not isinstance(dev.get("id"), str) or not _ID.match(dev["id"]) or dev["id"] in ids:
            raise Invalid("Jedes Gerät braucht eine eindeutige ID (a-z, 0-9, _ -)")
        ids.add(dev["id"])
        if dev.get("kind") not in DRIVERS:
            raise Invalid(f"{dev['id']}: unbekannter Typ")
        host = dev.get("host", "")
        if not isinstance(host, str) or not _HOST.match(host):
            raise Invalid(f"{dev['id']}: ungültige Adresse")
        for key, lo, hi in (("port", 1, 65535), ("unit", 0, 247)):
            if key in dev and (not isinstance(dev[key], int) or isinstance(dev[key], bool) or not lo <= dev[key] <= hi):
                raise Invalid(f"{dev['id']}: {key} {lo} bis {hi}")
        if "function" in dev and dev["function"] not in (3, 4):
            raise Invalid(f"{dev['id']}: Lesefunktion 3 oder 4")
        if "transport" in dev and dev["transport"] not in TRANSPORTS:
            raise Invalid(f"{dev['id']}: Transport tcp oder rtu_over_tcp")
        for key in ("enabled", "allow_writes", "multicast", "grid_meter"):
            if key in dev and not isinstance(dev[key], bool):
                raise Invalid(f"{dev['id']}: {key} ja/nein")
        for key in ("name", "serial", "register_map"):
            if key in dev and (not isinstance(dev[key], str) or len(dev[key]) > 100):
                raise Invalid(f"{dev['id']}: {key} Text")


def check_setting(key: str, value: Any, defaults: dict[str, Any]) -> None:
    if key == "devices":
        check_devices(value)
        return
    check_shape(value, defaults[key], key)
    if key == "tariff":
        merged = {**defaults["tariff"], **value}
        if merged["import_mode"] not in ("dynamic", "fixed"):
            raise Invalid("Tarif: dynamic oder fixed")
        # plausible ranges catch a lost decimal comma (32,5 typed as 325)
        _range(merged, "import_ct", 1, 150, "Strompreis (ct/kWh)")
        _range(merged, "dynamic_surcharge_ct", 0, 100, "Aufschlag (ct/kWh)")
        _range(merged, "feedin_ct", 0, 100, "Einspeisevergütung (ct/kWh)")
        _range(merged, "monthly_base_eur", 0, 200, "Grundpreis (€/Monat)")
        _range(merged, "vat_percent", 0, 100, "MwSt")
    if key == "retention":
        merged = {**defaults["retention"], **value}
        _range(merged, "samples_days", 0, 36500, "Aufbewahrung Messwerte")
        _range(merged, "events_days", 0, 36500, "Aufbewahrung Ereignisse")
    if key == "notifications":
        email = value.get("email", {})
        for addr in email.get("to", []):
            if not isinstance(addr, str) or "@" not in addr or len(addr) > 200:
                raise Invalid("E-Mail-Empfänger ungültig")
        discord = value.get("discord", {})
        hook = discord.get("webhook", "")
        if hook and hook != MASK and not _DISCORD.match(hook):
            raise Invalid("Discord: Webhook-Adresse von discord.com erwartet (https://discord.com/api/webhooks/…)")
        telegram = value.get("telegram", {})
        token = telegram.get("token", "")
        if token and token != MASK and not _TELEGRAM_TOKEN.match(token):
            raise Invalid("Telegram: Bot-Token im Format 123456:ABC… erwartet")
        chat = telegram.get("chat_id", "")
        if chat and not re.fullmatch(r"-?\d{1,20}|@[A-Za-z0-9_]{5,32}", chat):
            raise Invalid("Telegram: Chat-ID ist eine Zahl oder @kanalname")


# webhooks only to Discord itself: the server must not be made to post to other hosts
_DISCORD = re.compile(r"^https://(?:(?:ptb|canary)\.)?(?:discord\.com|discordapp\.com)/api/webhooks/\d+/[A-Za-z0-9_-]+$")
_TELEGRAM_TOKEN = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{30,50}$")
