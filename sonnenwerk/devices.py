"""Device drivers: SMA Sunny Boy, SMA Sunny Boy Storage (with grid values), ABB Terra AC.

SMA registers from the SMA Modbus documentation (unit ID 3, read with FC 3):
  30201 U32 Zustand (35 Fehler, 303 Aus, 307 Ok, 455 Warnung)
  30529 U32 Gesamtertrag Wh        30535 U32 Tagesertrag Wh
  30769/30957 S32 DC-Strom A/B mA   30771/30959 S32 DC-Spannung A/B 0.01 V
  30773/30961 S32 DC-Leistung A/B W 30775 S32 AC-Leistung W
  30783 U32 Netzspannung L1 0.01 V  30803 U32 Netzfrequenz 0.01 Hz
  30953 S32 Innentemperatur 0.1 °C
Storage:
  30845 U32 Ladezustand %           30849 S32 Batterietemperatur 0.1 °C
  30851 U32 Batteriespannung 0.01 V 30843 S32 Batteriestrom mA
  31393 U32 Ladeleistung W          31395 U32 Entladeleistung W
  31397 U64 Ladung gesamt Wh        31401 U64 Entladung gesamt Wh
  30865 S32 Netzbezug W             30867 S32 Netzeinspeisung W   (vom Sunny Home Manager)
  30581 U32 Netzbezug gesamt Wh     30583 U32 Einspeisung gesamt Wh

ABB Terra AC (Modbus communication v1.7, FC 3/6/16, big-endian):
  4006h U32 max. Strom 0.001 A   4008h U32 Fehlercode   400Ah U32 Steckerverriegelung
  400Ch U32 Ladezustand (Byte 2 Bits 0-6: 0 A, 1 B1, 2 B2, 3 C1, 4 C2, 5 sonstige)
  400Eh U32 aktive Stromgrenze 0.001 A   4010h-4014h U32 Strom L1-L3 0.001 A
  4016h-401Ah U32 Spannung L1-L3 0.1 V   401Ch U32 Leistung W   401Eh U32 Energie Sitzung Wh
  4020h U16 Kommunikations-Timeout s (Rücklesen)
  4100h U32 Stromgrenze setzen 0.001 A (< 6 A = Pause)   4105h U16 Sitzung 0 Start / 1 Stop
  4106h U16 Kommunikations-Timeout s (10..65535, Standard 60)
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .modbus import ModbusDevice, decode, encode_u32

SMA_STATUS = {35: "Fehler", 303: "Aus", 307: "Ok", 455: "Warnung", 16777213: "Nicht verfügbar"}
ABB_STATES = {
    0: ("A", "Kein Fahrzeug"),
    1: ("B1", "Fahrzeug verbunden, wartet auf Freigabe"),
    2: ("B2", "Bereit"),
    3: ("C1", "Fahrzeug bereit, pausiert"),
    4: ("C2", "Lädt"),
    5: ("F", "Sonstiger Zustand"),
}
ABB_LOCK = {
    0x0000: "Kein Kabel",
    0x0001: "Kabel an Wallbox, entriegelt",
    0x0011: "Kabel an Wallbox, verriegelt",
    0x0101: "Kabel an Wallbox und Fahrzeug, entriegelt",
    0x0111: "Kabel an Wallbox und Fahrzeug, verriegelt",
}

ABB_REG_CURRENT_LIMIT = 0x4100
ABB_REG_SESSION = 0x4105
ABB_REG_TIMEOUT = 0x4106


@dataclass
class DeviceState:
    id: str
    name: str
    kind: str
    online: bool = False
    last_ok: float | None = None
    last_error: str | None = None
    values: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "online": self.online,
            "last_ok": self.last_ok,
            "last_error": self.last_error,
            "values": self.values,
        }


class Driver:
    kind = ""

    def __init__(self, conf: dict[str, Any]):
        self.conf = conf
        self.id = conf["id"]
        self.name = conf.get("name") or conf["id"]
        self.conn = ModbusDevice(conf["host"], int(conf.get("port", 502)), int(conf.get("unit", 3)))
        self.state = DeviceState(self.id, self.name, self.kind)

    async def _get(self, address: int, kind: str) -> int | None:
        size = {"U16": 1, "S16": 1, "U32": 2, "S32": 2, "U64": 4}[kind]
        return decode(await self.conn.read(address, size), kind)

    async def poll(self) -> dict[str, Any]:
        raise NotImplementedError

    async def update(self) -> DeviceState:
        try:
            values = await self.poll()
        except Exception as exc:
            self.state.online = False
            self.state.last_error = str(exc)
            self.conn.close()
        else:
            self.state.values = values
            self.state.online = True
            self.state.last_ok = time.time()
            self.state.last_error = None
        return self.state

    def close(self) -> None:
        self.conn.close()


def _scale(value: int | None, factor: float) -> float | None:
    return None if value is None else value * factor


class SmaInverter(Driver):
    kind = "sma_inverter"

    async def poll(self) -> dict[str, Any]:
        g = self._get
        status = await g(30201, "U32")
        ac = await g(30775, "S32")
        dc_a = await g(30773, "S32")
        dc_b = await g(30961, "S32")
        return {
            "power_w": max(0, ac or 0),  # NaN at night
            "total_wh": await g(30529, "U32"),
            "day_wh": await g(30535, "U32"),
            "dc_power_a_w": max(0, dc_a or 0),
            "dc_power_b_w": max(0, dc_b or 0),
            "dc_voltage_a_v": _scale(await g(30771, "S32"), 0.01),
            "dc_voltage_b_v": _scale(await g(30959, "S32"), 0.01),
            "grid_voltage_v": _scale(await g(30783, "U32"), 0.01),
            "frequency_hz": _scale(await g(30803, "U32"), 0.01),
            "temperature_c": _scale(await g(30953, "S32"), 0.1),
            "status_code": status,
            "status": SMA_STATUS.get(status or 0, str(status)),
        }


class SmaStorage(Driver):
    kind = "sma_storage"

    async def poll(self) -> dict[str, Any]:
        g = self._get
        status = await g(30201, "U32")
        values = {
            "soc": await g(30845, "U32"),
            "charge_w": await g(31393, "U32") or 0,
            "discharge_w": await g(31395, "U32") or 0,
            "charge_total_wh": await g(31397, "U64"),
            "discharge_total_wh": await g(31401, "U64"),
            "battery_voltage_v": _scale(await g(30851, "U32"), 0.01),
            "battery_current_a": _scale(await g(30843, "S32"), 0.001),
            "battery_temperature_c": _scale(await g(30849, "S32"), 0.1),
            "status_code": status,
            "status": SMA_STATUS.get(status or 0, str(status)),
        }
        # grid values measured by the Sunny Home Manager, relayed by the storage inverter
        values["grid_import_w"] = max(0, await g(30865, "S32") or 0)
        values["grid_export_w"] = max(0, await g(30867, "S32") or 0)
        values["grid_import_total_wh"] = await g(30581, "U32")
        values["grid_export_total_wh"] = await g(30583, "U32")
        return values


class AbbTerraAC(Driver):
    kind = "abb_terra_ac"

    async def poll(self) -> dict[str, Any]:
        w = await self.conn.read(0x4006, 0x1A)  # 4006h..401Fh, contiguous

        def u32(addr: int) -> int:
            i = addr - 0x4006
            return (w[i] << 16) | w[i + 1]

        state_raw = u32(0x400C)
        state_byte = (state_raw >> 8) & 0xFF  # byte 2 of the four (big-endian)
        state = state_byte & 0x7F
        code, text = ABB_STATES.get(state, ("?", f"Unbekannt ({state})"))
        lock = u32(0x400A)
        try:
            timeout = (await self.conn.read(0x4020, 1))[0]
        except Exception:
            timeout = None
        return {
            "max_current_a": u32(0x4006) / 1000,
            "error_code": u32(0x4008),
            "lock_raw": lock,
            "lock": ABB_LOCK.get(lock, hex(lock)),
            "plugged": bool(lock & 0x0100) or state in (1, 2, 3, 4),
            "state_raw": state_raw,
            "state": code,
            "state_text": text,
            "charging": state == 4,
            "below_limit": bool(state_byte & 0x80),
            "current_limit_a": u32(0x400E) / 1000,
            "current_a": [u32(0x4010) / 1000, u32(0x4012) / 1000, u32(0x4014) / 1000],
            "voltage_v": [u32(0x4016) / 10, u32(0x4018) / 10, u32(0x401A) / 10],
            "power_w": u32(0x401C),
            "session_wh": u32(0x401E),
            "comm_timeout_s": timeout,
        }

    async def set_current_limit(self, amps: float) -> None:
        await self.conn.write(ABB_REG_CURRENT_LIMIT, encode_u32(round(max(0.0, amps) * 1000)))

    async def set_session(self, start: bool) -> None:
        await self.conn.write(ABB_REG_SESSION, [0 if start else 1])

    async def set_comm_timeout(self, seconds: int) -> None:
        await self.conn.write(ABB_REG_TIMEOUT, [max(10, min(65535, int(seconds)))])


DRIVERS = {cls.kind: cls for cls in (SmaInverter, SmaStorage, AbbTerraAC)}


def make_driver(conf: dict[str, Any]) -> Driver | None:
    cls = DRIVERS.get(conf.get("kind", ""))
    if cls is None or not conf.get("enabled", True) or not conf.get("host"):
        return None
    return cls(conf)
