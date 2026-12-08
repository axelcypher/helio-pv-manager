"""Checks for settings sent by the UI. A wrong type must never reach the control loop."""

from __future__ import annotations

import re
from datetime import date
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
    _range(merged, "car_target_soc", 20, 100, "Auto laden bis")
    _range(merged, "car_min_soc", 0, 90, "Auto mindestens")
    if float(merged["car_min_soc"]) > 0 and float(merged["car_min_soc"]) >= float(merged["car_target_soc"]):
        raise Invalid("„Mindestens“ muss unter „Laden bis“ liegen")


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
        from .settings import blocked_host
        if blocked_host(host):
            raise Invalid(f"{dev['id']}: {host} ist gesperrt (HELIO_BLOCKED_HOSTS) und darf nicht abgefragt werden")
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
        if dev.get("soc_formula") is not None:
            check_soc_formula(dev["id"], dev["soc_formula"])


_PROBE = re.compile(r"^[a-z0-9_]{1,32}$")


def check_soc_formula(dev_id: str, f: Any) -> None:
    """State-of-charge formula for a helio-obd adapter, computed by Helio from the adapter's
    discovery answers: probe name, byte index/count, scale and offset (like the firmware)."""
    if not isinstance(f, dict) or set(f) - {"probe", "byte_index", "byte_count", "scale", "offset"}:
        raise Invalid(f"{dev_id}: Akkustand-Formel: probe, byte_index, byte_count, scale, offset")
    if not isinstance(f.get("probe"), str) or not _PROBE.match(f["probe"]):
        raise Invalid(f"{dev_id}: Akkustand-Formel: Name der Anfrage (z. B. probe_1)")
    bi, bc = f.get("byte_index"), f.get("byte_count", 1)
    if not isinstance(bi, int) or isinstance(bi, bool) or not 0 <= bi <= 63:
        raise Invalid(f"{dev_id}: Akkustand-Formel: Byte 0 bis 63")
    if bc not in (1, 2) or isinstance(bc, bool):
        raise Invalid(f"{dev_id}: Akkustand-Formel: 1 oder 2 Bytes")
    for key in ("scale", "offset"):
        if not _is_number(f.get(key)) or not -1000 <= f[key] <= 1000:
            raise Invalid(f"{dev_id}: Akkustand-Formel: {key} Zahl")


_INPUT = re.compile(r"^[a-z0-9_-]{1,32}:[AB]$")


def check_roofs(roofs: Any, device_ids: set[str] | None = None) -> None:
    if not isinstance(roofs, list) or len(roofs) > 12:
        raise Invalid("Liste von Dachflächen erwartet (höchstens 12)")
    ids: set[str] = set()
    used: set[str] = set()
    for roof in roofs:
        if not isinstance(roof, dict) or set(roof) - {"id", "name", "inputs", "kwp", "orientation", "building", "tilt"}:
            raise Invalid("Jede Dachfläche braucht id, name und inputs")
        if not isinstance(roof.get("id"), str) or not _ID.match(roof["id"]) or roof["id"] in ids:
            raise Invalid("Jede Dachfläche braucht eine eindeutige ID (a-z, 0-9, _ -)")
        ids.add(roof["id"])
        name = roof.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 40:
            raise Invalid(f"{roof['id']}: Name (1 bis 40 Zeichen)")
        inputs = roof.get("inputs")
        if not isinstance(inputs, list) or not inputs or len(inputs) > 12:
            raise Invalid(f"{name}: mindestens ein Wechselrichter-Eingang")
        for inp in inputs:
            if not isinstance(inp, str) or not _INPUT.match(inp):
                raise Invalid(f"{name}: Eingang im Format gerät:A oder gerät:B")
            if device_ids is not None and inp.split(":")[0] not in device_ids:
                raise Invalid(f"{name}: Gerät {inp.split(':')[0]} ist nicht eingerichtet")
            if inp in used:
                raise Invalid(f"{inp} ist mehreren Dachflächen zugeordnet")
            used.add(inp)
        if "kwp" in roof and roof["kwp"] is not None and (not _is_number(roof["kwp"]) or not 0 < roof["kwp"] <= 100):
            raise Invalid(f"{name}: kWp 0 bis 100")
        if "orientation" in roof and roof["orientation"] not in (None, "", "Ost", "Südost", "Süd", "Südwest", "West", "Nordwest", "Nord", "Nordost"):
            raise Invalid(f"{name}: unbekannte Ausrichtung")
        if roof.get("tilt") is not None and (not _is_number(roof["tilt"]) or not 0 <= roof["tilt"] <= 90):
            raise Invalid(f"{name}: Neigung 0 bis 90 Grad")
        if roof.get("building") is not None and (not isinstance(roof["building"], str) or not _ID.match(roof["building"])):
            raise Invalid(f"{name}: Gebäude-ID (a-z, 0-9, _ -)")


TILES = ("modul", "haupthaus", "gartenhaus", "schuppen")


def check_flow(flow: Any) -> None:
    if not isinstance(flow, dict) or set(flow) - {"view", "buildings"}:
        raise Invalid("Energiefluss: view und buildings erwartet")
    if "view" in flow and flow["view"] not in ("icons", "house"):
        raise Invalid("Energiefluss: Ansicht icons oder house")
    buildings = flow.get("buildings", [])
    if not isinstance(buildings, list) or len(buildings) > 4:
        raise Invalid("Höchstens 4 Gebäude")
    ids: set[str] = set()
    for b in buildings:
        if not isinstance(b, dict) or set(b) - {"id", "name", "tile"}:
            raise Invalid("Jedes Gebäude braucht id, name und tile")
        if not isinstance(b.get("id"), str) or not _ID.match(b["id"]) or b["id"] in ids:
            raise Invalid("Jedes Gebäude braucht eine eindeutige ID (a-z, 0-9, _ -)")
        ids.add(b["id"])
        if not isinstance(b.get("name"), str) or not b["name"].strip() or len(b["name"]) > 40:
            raise Invalid(f"{b['id']}: Name (1 bis 40 Zeichen)")
        if b.get("tile") not in TILES:
            raise Invalid(f"{b['name']}: unbekannte Kachel")


def check_setting(key: str, value: Any, defaults: dict[str, Any], device_ids: set[str] | None = None) -> None:
    if key == "devices":
        check_devices(value)
        return
    if key == "roofs":
        check_roofs(value, device_ids)
        return
    if key == "flow":
        check_flow(value)
        return
    shape = defaults[key]
    if key == "site" and isinstance(value, dict):
        # the location may stay empty (no forecast, no expected yield): numbers or null
        shape = {**shape, "lat": 0.0, "lon": 0.0}
        value = {k: v for k, v in value.items() if not (k in ("lat", "lon") and v is None)}
    check_shape(value, shape, key)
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
    if key == "site":
        merged = {**defaults["site"], **value}
        _range(merged, "pv_kwp", 0, 1000, "Anlagenleistung (kWp)")
        _range(merged, "battery_kwh", 0, 1000, "Batteriekapazität (kWh)")
        _range(merged, "co2_g_per_kwh", 0, 2000, "CO₂-Faktor")
        for k, lo, hi, label in (("lat", -90, 90, "Breitengrad"), ("lon", -180, 180, "Längengrad")):
            if merged.get(k) is not None and (not _is_number(merged[k]) or not lo <= merged[k] <= hi):
                raise Invalid(f"Standort: {label} {lo} bis {hi}")
        if (merged.get("lat") is None) != (merged.get("lon") is None):
            raise Invalid("Standort: Breiten- und Längengrad gehören zusammen")
        if merged["commissioned"]:
            try:
                ok = isinstance(merged["commissioned"], str) and len(merged["commissioned"]) == 10 and date.fromisoformat(merged["commissioned"])
            except ValueError:
                ok = False
            if not ok:
                raise Invalid("Inbetriebnahme: Datum JJJJ-MM-TT")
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
