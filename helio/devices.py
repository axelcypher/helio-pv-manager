"""Device drivers: SMA Sunny Boy, SMA Sunny Tripower Smart Energy (hybrid), SMA Sunny Boy
Storage (with grid values), ABB Terra AC, and the vehicle adapter helio-obd (HTTP, read-only).

SMA registers from the SMA Modbus documentation (unit ID 3; the Sunny Boys at the site
answer FC 4, input registers, which is the default here; FC 3 reads the same values):
  30201 U32 Zustand (35 Fehler, 303 Aus, 307 Ok, 455 Warnung)
  30529 U32 Gesamtertrag Wh        30535 U32 Tagesertrag Wh
  30769/30957 S32 DC-Strom A/B mA   30771/30959 S32 DC-Spannung A/B 0.01 V
  30773/30961 S32 DC-Leistung A/B W 30775 S32 AC-Leistung W
  30783 U32 Netzspannung L1 0.01 V  30803 U32 Netzfrequenz 0.01 Hz
  30953 S32 Innentemperatur 0.1 °C
  30865/30867 S32 Netzbezug/Einspeisung W, 30581/30583 U32 Zähler Wh (vom Sunny Home
  Manager, auf der Anlage von beiden Sunny Boys gemeldet; Option `grid_meter`)
Storage:
  30845 U32 Ladezustand %           30849 S32 Batterietemperatur 0.1 °C
  30851 U32 Batteriespannung 0.01 V 30843 S32 Batteriestrom mA
  31393 U32 Ladeleistung W          31395 U32 Entladeleistung W
  31397 U64 Ladung gesamt Wh        31401 U64 Entladung gesamt Wh  (fehlen beim STP SE)
  30955 U32 Batteriestatus (2291 Standby, 2292 Laden, 2293 Entladen)
Hybrid (Sunny Tripower Smart Energy): Storage-Register plus 30773/30961 PV-DC-Leistung,
  30775 AC-Leistung inkl. Batterie, 30529/30535 Ertrag, 31253 Netzspannung L1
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
  ab Firmware 1.8 (ABB-Dokument v1.9+): 4004h U32 Firmware (Bytes Major, Minor, Patch),
  4024h U16 Rückfallgrenze A (Rücklesen), 4109h U16 Rückfallgrenze setzen A: der Strom, den
  die Wallbox nach dem Kommunikations-Timeout nutzt. Ältere Firmware antwortet mit Exception 02.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import asyncio
import logging
import math
import socket
import struct

import httpx

from .modbus import ModbusDevice, ModbusExceptionResponse, decode, encode_u32

log = logging.getLogger(__name__)

BATTERY_STATUS = {2291: "Standby", 2292: "Lädt", 2293: "Entlädt", 303: "Aus"}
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
ABB_REG_FALLBACK = 0x4109
ABB_REG_FALLBACK_READ = 0x4024
ABB_REG_FIRMWARE = 0x4004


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
    default_fc = 3
    default_unit = 3

    def __init__(self, conf: dict[str, Any]):
        self.conf = conf
        self.id = conf["id"]
        self.name = conf.get("name") or conf["id"]
        # writes to this device need its own switch on top of HELIO_CONTROL; real
        # devices start with it off until the write test passed (Option B)
        self.writes_allowed = bool(conf.get("allow_writes", False))
        self.conn = ModbusDevice(
            conf["host"],
            int(conf.get("port", 502)),
            int(conf.get("unit", self.default_unit)),
            transport=conf.get("transport") or "tcp",
            read_fc=int(conf.get("function") or self.default_fc),
        )
        self.state = DeviceState(self.id, self.name, self.kind)

    async def _get(self, address: int, kind: str) -> int | None:
        size = {"U16": 1, "S16": 1, "U32": 2, "S32": 2, "U64": 4}[kind]
        return decode(await self.conn.read(address, size), kind)

    async def _opt(self, address: int, kind: str) -> int | None:
        """A register the model may not have: an exception answer reads as missing."""
        try:
            return await self._get(address, kind)
        except ModbusExceptionResponse:
            return None

    async def poll(self) -> dict[str, Any]:
        raise NotImplementedError

    async def update(self) -> DeviceState:
        try:
            values = await self.poll()
        except Exception as exc:
            self.state.online = False
            self.state.last_error = str(exc)
            if self.conn is not None:
                self.conn.close()
        else:
            self.state.values = values
            self.state.online = True
            self.state.last_ok = time.time()
            self.state.last_error = None
        return self.state

    def close(self) -> None:
        self.conn.close()


class SmaDriver(Driver):
    async def _grid(self) -> dict[str, Any]:
        """Grid values of the Sunny Home Manager, which the Sunny Boys at the site relay
        (verified 28.11.: both inverters report the same values)."""
        g = self._get
        imp, exp = await g(30865, "S32"), await g(30867, "S32")
        if imp is None and exp is None:
            return {}
        return {
            "grid_import_w": max(0, imp or 0),
            "grid_export_w": max(0, exp or 0),
            "grid_import_total_wh": await g(30581, "U32"),
            "grid_export_total_wh": await g(30583, "U32"),
        }


def _scale(value: int | None, factor: float) -> float | None:
    return None if value is None else value * factor


class SmaInverter(SmaDriver):
    kind = "sma_inverter"
    default_fc = 4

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
            "dc_current_a_a": _scale(await g(30769, "S32"), 0.001),
            "dc_current_b_a": _scale(await g(30957, "S32"), 0.001),
            "grid_voltage_v": _scale(await g(30783, "U32"), 0.01),
            "frequency_hz": _scale(await g(30803, "U32"), 0.01),
            "temperature_c": _scale(await g(30953, "S32"), 0.1),
            "status_code": status,
            "status": SMA_STATUS.get(status or 0, str(status)),
            **(await self._grid() if self.conf.get("grid_meter") else {}),
        }

class SmaStorage(SmaDriver):
    kind = "sma_storage"
    default_fc = 4

    async def poll(self) -> dict[str, Any]:
        g = self._get
        status = await g(30201, "U32")
        values = {
            "soc": await g(30845, "U32"),
            "charge_w": await g(31393, "U32") or 0,
            "discharge_w": await g(31395, "U32") or 0,
            # missing on the Sunny Tripower Smart Energy (exception 02): the app integrates
            "charge_total_wh": await self._opt(31397, "U64"),
            "discharge_total_wh": await self._opt(31401, "U64"),
            "battery_status_code": await self._opt(30955, "U32"),
            "battery_voltage_v": _scale(await g(30851, "U32"), 0.01),
            "battery_current_a": _scale(await g(30843, "S32"), 0.001),
            "battery_temperature_c": _scale(await g(30849, "S32"), 0.1),
            "status_code": status,
            "status": SMA_STATUS.get(status or 0, str(status)),
        }
        values["battery_status"] = BATTERY_STATUS.get(values["battery_status_code"] or 0)
        # grid values measured by the Sunny Home Manager, relayed by the storage inverter
        values.update(await self._grid())
        return values


class SmaHybrid(SmaStorage):
    """Sunny Tripower Smart Energy: PV inputs and a battery in one inverter (
    STP 8.0 SE at .12 with a battery). Generation is
    the DC power of both PV inputs; the AC power 30775 includes the battery and is used
    for the house balance."""

    kind = "sma_hybrid"

    async def poll(self) -> dict[str, Any]:
        values = await super().poll()
        g = self._get
        dc_a = await g(30773, "S32")
        dc_b = await g(30961, "S32")
        ac = await g(30775, "S32")
        values.update(
            {
                "power_w": max(0, dc_a or 0) + max(0, dc_b or 0),
                "ac_power_w": ac,  # None = NaN (night, or while charging from the grid)
                "total_wh": await g(30529, "U32"),
                "day_wh": await g(30535, "U32"),
                "dc_power_a_w": max(0, dc_a or 0),
                "dc_power_b_w": max(0, dc_b or 0),
                "dc_voltage_a_v": _scale(await g(30771, "S32"), 0.01),
                "dc_voltage_b_v": _scale(await g(30959, "S32"), 0.01),
                "dc_current_a_a": _scale(await g(30769, "S32"), 0.001),
                "dc_current_b_a": _scale(await g(30957, "S32"), 0.001),
                "grid_voltage_v": _scale(await self._opt(31253, "U32"), 0.01),
                "frequency_hz": _scale(await g(30803, "U32"), 0.01),
            }
        )
        return values


class AbbTerraAC(Driver):
    """Register map "abb_v1.7" (ABB Terra AC Modbus communication v1.7). The gateway at
    der Anlage answers on another map (Exception 02 at 4000h); a further map is added here as
    a new value of `register_map` once the model is known, and until then the driver reports
    the device as not readable instead of guessing."""

    kind = "abb_terra_ac"
    default_unit = 1
    MAPS = ("abb_v1.7",)

    def __init__(self, conf: dict[str, Any]):
        super().__init__(conf)
        self.register_map = conf.get("register_map") or "abb_v1.7"
        # read once; None = not answered (older firmware or the gateway refuses 4004h)
        self.firmware: str | None = None
        self._firmware_read = False
        # the fallback limit (4024h/4109h) exists from firmware 1.8; False after Exception 02
        self.fallback_supported: bool | None = None

    async def _firmware(self) -> str | None:
        if not self._firmware_read:
            try:
                w = await self.conn.read(ABB_REG_FIRMWARE, 2)
                self.firmware = f"{w[0] >> 8}.{w[0] & 0xFF}.{w[1] >> 8}"
                self._firmware_read = True
            except ModbusExceptionResponse:
                self._firmware_read = True
            except Exception:  # noqa: BLE001 - try again on the next poll
                pass
        return self.firmware

    async def _fallback_limit(self) -> int | None:
        if self.fallback_supported is False:
            return None
        try:
            value = (await self.conn.read(ABB_REG_FALLBACK_READ, 1))[0]
        except ModbusExceptionResponse:
            self.fallback_supported = False
            return None
        except Exception:  # noqa: BLE001 - unknown this time, not unsupported
            return None
        self.fallback_supported = True
        return value

    async def poll(self) -> dict[str, Any]:
        if self.register_map not in self.MAPS:
            raise RuntimeError(f"Registerkarte {self.register_map} nicht unterstützt")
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
            # None: this firmware has no fallback limit (or it was not readable this time)
            "fallback_limit_a": await self._fallback_limit(),
            "fallback_supported": self.fallback_supported,
            "firmware": await self._firmware(),
        }

    async def set_current_limit(self, amps: float) -> None:
        await self.conn.write(ABB_REG_CURRENT_LIMIT, encode_u32(round(max(0.0, amps) * 1000)))

    async def set_fallback_limit(self, amps: float) -> None:
        """The current the charger uses after the communication timeout (whole amps)."""
        await self.conn.write(ABB_REG_FALLBACK, [max(0, min(32, int(amps)))])

    async def set_session(self, start: bool) -> None:
        await self.conn.write(ABB_REG_SESSION, [0 if start else 1])

    async def set_comm_timeout(self, seconds: int) -> None:
        await self.conn.write(ABB_REG_TIMEOUT, [max(10, min(65535, int(seconds)))])


SPEEDWIRE_GROUP = "239.12.255.254"
SPEEDWIRE_PORT = 9522


def parse_speedwire(data: bytes) -> dict[str, Any] | None:
    """SMA Energy Meter / Sunny Home Manager 2.0 datagram (Speedwire, protocol 0x6069).
    OBIS entries from byte 28: channel, index, type, tariff, then a U32 (type 4, current
    value in 0.1 W) or U64 (type 8, counter in Ws)."""
    if len(data) < 28 or data[:4] != b"SMA\0":
        return None
    if struct.unpack(">H", data[16:18])[0] != 0x6069:
        return None
    serial = struct.unpack(">I", data[20:24])[0]
    end = min(len(data), 16 + struct.unpack(">H", data[12:14])[0])
    values: dict[tuple[int, int], int] = {}
    pos = 28
    while pos + 4 <= end:
        channel, index, typ, _tariff = data[pos:pos + 4]
        pos += 4
        if typ == 4 and pos + 4 <= end:
            values[(index, 4)] = struct.unpack(">I", data[pos:pos + 4])[0]
            pos += 4
        elif typ == 8 and pos + 8 <= end:
            values[(index, 8)] = struct.unpack(">Q", data[pos:pos + 8])[0]
            pos += 8
        elif channel == 144:  # software version, 4 bytes
            pos += 4
        else:
            break
    if (1, 4) not in values or (2, 4) not in values:
        return None
    return {
        "serial": serial,
        "grid_import_w": values[(1, 4)] / 10,
        "grid_export_w": values[(2, 4)] / 10,
        "grid_import_total_wh": values[(1, 8)] / 3600 if (1, 8) in values else None,
        "grid_export_total_wh": values[(2, 8)] / 3600 if (2, 8) in values else None,
    }


class _SpeedwireProtocol(asyncio.DatagramProtocol):
    def __init__(self, sink: "SmaEnergyMeter"):
        self.sink = sink

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.sink.received(data, addr[0])


class SmaEnergyMeter(Driver):
    """Grid import/export from a Sunny Home Manager 2.0 or SMA Energy Meter. They have no
    Modbus; they send Speedwire datagrams about once per second, by multicast in the LAN
    (does not cross the VPN tunnel) or by unicast to configured addresses. This driver
    listens on UDP 9522 (`port`), optionally joins the multicast group, and accepts only the
    serial number in `serial` (and the sender `host`, if given)."""

    kind = "sma_energy_meter"
    STALE_S = 10.0

    def __init__(self, conf: dict[str, Any]):
        self.conf = conf
        self.id = conf["id"]
        self.name = conf.get("name") or conf["id"]
        self.writes_allowed = False
        self.state = DeviceState(self.id, self.name, self.kind)
        self.listen_port = int(conf.get("port") or SPEEDWIRE_PORT)
        self.serial = int(conf["serial"]) if str(conf.get("serial") or "").isdigit() else None
        self.sender = conf.get("host") or ""
        self.multicast = bool(conf.get("multicast", True))
        self._transport: asyncio.DatagramTransport | None = None
        self._last: dict[str, Any] | None = None
        self._last_ts = 0.0
        self.conn = None

    def received(self, data: bytes, sender: str) -> None:
        if self.sender and sender != self.sender:
            return
        parsed = parse_speedwire(data)
        if parsed is None or (self.serial is not None and parsed["serial"] != self.serial):
            return
        self._last, self._last_ts = parsed, time.time()

    async def _listen(self) -> None:
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", self.listen_port))
        if self.multicast:
            try:
                mreq = struct.pack("4s4s", socket.inet_aton(SPEEDWIRE_GROUP), socket.inet_aton("0.0.0.0"))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            except OSError as exc:
                log.info("Speedwire-Multicast nicht verfügbar (%s), nur Unicast", exc)
        self._transport, _ = await loop.create_datagram_endpoint(lambda: _SpeedwireProtocol(self), sock=sock)

    async def poll(self) -> dict[str, Any]:
        if self._transport is None:
            await self._listen()
        if self._last is None or time.time() - self._last_ts > self.STALE_S:
            raise RuntimeError(f"keine Speedwire-Daten auf UDP {self.listen_port}")
        return dict(self._last)

    def close(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class HelioObd(Driver):
    """Vehicle adapter helio-obd: an ESP32 on the OBD port of
    the car that reads the state of charge over CAN and serves it as JSON at
    `GET http://<host>:<port>/api/state`. Helio only reads from it; it never writes, and the
    charging control does not use its values.

    The adapter sleeps whenever the car rests (it only works while the car charges or is on),
    so "not reachable" is its normal state most of the day. Therefore:
    - the request runs in a background task: a sleeping adapter (connect timeout) never
      delays the poll round, and with it the charging control;
    - it is asked at most every MIN_INTERVAL_S seconds;
    - the last values stay in `state.values` while it is offline, with `soc_time` (when the
      adapter measured the state of charge) and `state.last_ok` (when Helio last reached it);
    - `sleepy = True`: the engine sends no offline/back-online notices for it.
    """

    kind = "helio_obd"
    sleepy = True
    MIN_INTERVAL_S = 30.0
    TIMEOUT_S = 4.0
    # the adapter serves HTTP on 8080, the port the VPN firewall already allows for Modbus
    DEFAULT_PORT = 8080

    def __init__(self, conf: dict[str, Any], transport: httpx.AsyncBaseTransport | None = None):
        self.conf = conf
        self.id = conf["id"]
        self.name = conf.get("name") or conf["id"]
        self.writes_allowed = False
        self.conn = None
        self.state = DeviceState(self.id, self.name, self.kind)
        base = f"http://{conf['host']}:{int(conf.get('port') or self.DEFAULT_PORT)}/api"
        self.url = f"{base}/state"
        self.probes_url = f"{base}/probes"
        self._transport = transport  # tests inject an httpx.MockTransport
        self._task: asyncio.Task | None = None
        self._last_try = float("-inf")

    # Used while the adapter itself has no state-of-charge formula: the standard OBD-II PID 015B
    # ("hybrid/EV battery pack remaining life", A*100/255) from the adapter's discovery probes.
    # A formula in the device settings ("soc_formula") replaces it.
    DEFAULT_FORMULA = {"probe": "obd_015b", "byte_index": 2, "byte_count": 1, "scale": 100 / 255, "offset": 0.0}

    def formula(self) -> dict[str, Any]:
        f = self.conf.get("soc_formula")
        return {**self.DEFAULT_FORMULA, **f} if isinstance(f, dict) and f.get("probe") else dict(self.DEFAULT_FORMULA)

    @staticmethod
    def compute_soc(formula: dict[str, Any], answer: str) -> float | None:
        """Same rule as the adapter firmware (obdlogic computeSoc): byte(s) of the answer
        payload times scale plus offset; a negative answer or an implausible result is None."""
        try:
            payload = bytes.fromhex(answer or "")
        except ValueError:
            return None
        i, n = int(formula["byte_index"]), int(formula["byte_count"])
        if not payload or payload[0] == 0x7F or n not in (1, 2) or i < 0 or i + n > len(payload):
            return None
        raw = int.from_bytes(payload[i:i + n], "big")
        v = raw * float(formula["scale"]) + float(formula["offset"])
        if not -1.0 <= v <= 101.0:  # a wrong byte, not a rounding error
            return None
        return round(min(100.0, max(0.0, v)), 1)

    def _estimate(self, probes: Any) -> tuple[float, int | None] | None:
        f = self.formula()
        for p in probes if isinstance(probes, list) else []:
            if isinstance(p, dict) and p.get("name") == f["probe"] and isinstance(p.get("last_answer"), str):
                v = self.compute_soc(f, p["last_answer"])
                if v is not None:
                    t = _num(p.get("last_time"))
                    return v, int(t) if t is not None and math.isfinite(t) and t > 0 else None
        return None

    async def poll(self) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.TIMEOUT_S, transport=self._transport) as client:
            r = await client.get(self.url)
            r.raise_for_status()
            data = r.json()
            if not isinstance(data, dict):
                raise RuntimeError("Antwort des Adapters ist kein JSON-Objekt")
            soc = data.get("soc") if isinstance(data.get("soc"), dict) else {}
            value = _num(soc.get("value"))
            value = value if value is not None and 0 <= value <= 100 else None
            soc_time = int(soc["time"]) if _num(soc.get("time")) else None
            estimated = False
            if value is None:
                # no formula on the adapter (or no fitting answer): compute it from the last
                # discovery answers, read-only like the state request
                try:
                    pr = await client.get(self.probes_url)
                    pr.raise_for_status()
                    est = self._estimate(pr.json())
                except (httpx.HTTPError, ValueError, TypeError, OverflowError):
                    est = None
                if est is not None:
                    value, soc_time = est
                    estimated = True
        return {
            # percent; from the adapter's own formula, else estimated by Helio (soc_estimated)
            "soc": value,
            # unix time of that measurement (adapter clock, NTP), None if never measured
            "soc_time": soc_time,
            "soc_estimated": estimated,
            "soc_error": str(soc.get("error") or ""),
            "car_awake": bool(data.get("car_awake")),
            "board_volts": _num(data.get("volts")),
            "firmware": str(data.get("fw") or ""),
            "discovery": bool((data.get("discovery") or {}).get("enabled")) if isinstance(data.get("discovery"), dict) else False,
        }

    async def _fetch(self) -> None:
        try:
            values = await self.poll()
        except Exception as exc:  # noqa: BLE001 - asleep or unreachable: keep the last values
            self.state.online = False
            self.state.last_error = str(exc) or type(exc).__name__
        else:
            self.state.values = values
            self.state.online = True
            self.state.last_ok = time.time()
            self.state.last_error = None

    async def update(self) -> DeviceState:
        """Starts a background request when due and returns at once with the last state."""
        now = time.monotonic()
        if (self._task is None or self._task.done()) and now - self._last_try >= self.MIN_INTERVAL_S:
            self._last_try = now
            self._task = asyncio.create_task(self._fetch())
        return self.state

    def close(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()


DRIVERS = {cls.kind: cls for cls in (SmaInverter, SmaHybrid, SmaStorage, AbbTerraAC, SmaEnergyMeter, HelioObd)}
DRIVER_LABELS = {
    "sma_inverter": "SMA Wechselrichter",
    "sma_hybrid": "SMA Hybrid-Wechselrichter (PV und Batterie)",
    "sma_storage": "SMA Batteriewechselrichter",
    "sma_energy_meter": "SMA Home Manager / Energy Meter (Speedwire)",
    "abb_terra_ac": "ABB Terra AC Wallbox",
    "helio_obd": "Auto-Akkustand (helio-obd, OBD-Adapter)",
}


def make_driver(conf: dict[str, Any]) -> Driver | None:
    cls = DRIVERS.get(conf.get("kind", ""))
    if cls is None or not conf.get("enabled", True):
        return None
    if cls is not SmaEnergyMeter and not conf.get("host"):
        return None
    from .settings import blocked_host
    if blocked_host(conf.get("host")):
        return None
    return cls(conf)
