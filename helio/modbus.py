"""Modbus access with value decoding (big-endian words, SMA/ABB NaN conventions).

Transports: "tcp" (Modbus TCP, MBAP header) and "rtu_over_tcp" (RTU frames with CRC
tunnelled through a TCP socket, as serial-to-Ethernet gateways like the RS485
at the wallbox do). Reads use FC 3 (holding) or FC 4 (input registers) per device."""

from __future__ import annotations

import asyncio
import logging
from typing import Sequence

from pymodbus import FramerType
from pymodbus.client import AsyncModbusTcpClient

TRANSPORTS = {"tcp": FramerType.SOCKET, "rtu_over_tcp": FramerType.RTU}

log = logging.getLogger(__name__)

NAN_U16 = 0xFFFF
NAN_S16 = 0x8000
NAN_U32 = 0xFFFFFFFF
NAN_S32 = 0x80000000
NAN_U64 = 0xFFFFFFFFFFFFFFFF



# set by the app: awaited before every write, raises when this replica may not write
_write_guard = None


def set_write_guard(guard) -> None:
    global _write_guard
    _write_guard = guard


class ModbusError(Exception):
    pass


class ModbusExceptionResponse(ModbusError):
    """The device answered, but with a Modbus exception (e.g. 02: register does not exist)."""


def words_to_int(words: Sequence[int]) -> int:
    value = 0
    for w in words:
        value = (value << 16) | (w & 0xFFFF)
    return value


def decode(words: Sequence[int], kind: str) -> int | None:
    """Decode U16/S16/U32/S32/U64; SMA marks missing values with all-ones (unsigned) or
    the minimum (signed), which come back as None."""
    raw = words_to_int(words)
    if kind == "U16":
        return None if raw == NAN_U16 else raw
    if kind == "S16":
        return None if raw == NAN_S16 else (raw - 0x10000 if raw & 0x8000 else raw)
    if kind == "U32":
        return None if raw in (NAN_U32, 0x7FFFFFFF) else raw
    if kind == "S32":
        return None if raw == NAN_S32 else (raw - 0x100000000 if raw & 0x80000000 else raw)
    if kind == "U64":
        return None if raw == NAN_U64 else raw
    raise ValueError(kind)


def encode_u32(value: int) -> list[int]:
    value = int(value) & 0xFFFFFFFF
    return [(value >> 16) & 0xFFFF, value & 0xFFFF]


WRITE_DEADLINE = 4.0  # seconds a device write may take from the fence to the reply


def _harden(client) -> None:
    """A write that did not get through must never arrive late (after a newer write, or
    after another leader took over): unsent data is dropped after a few seconds, and
    closing the socket discards it at once (RST) instead of retransmitting for minutes."""
    import socket
    import struct

    try:
        sock = client.ctx.transport.get_extra_info("socket")
        if sock is None:
            return
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        if hasattr(socket, "TCP_USER_TIMEOUT"):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 3000)
    except Exception:  # noqa: BLE001 - only the extra safety is missing
        log.debug("Socket-Optionen nicht gesetzt", exc_info=True)


class ModbusDevice:
    """One TCP connection to one device; reconnects on the next call after an error."""

    def __init__(self, host: str, port: int, unit: int, timeout: float = 3.0, transport: str = "tcp", read_fc: int = 3):
        if transport not in TRANSPORTS:
            raise ValueError(f"unbekannter Transport {transport}")
        if read_fc not in (3, 4):
            raise ValueError("Lesefunktion 3 oder 4")
        self.host = host
        self.port = port
        self.unit = unit
        self.timeout = timeout
        self.transport = transport
        self.read_fc = read_fc
        self._client: AsyncModbusTcpClient | None = None
        self._lock = asyncio.Lock()

    async def _ensure(self) -> AsyncModbusTcpClient:
        if self._client is None or not self._client.connected:
            if self._client is not None:
                self._client.close()
            # RTU answers carry no number: after a repeated request a late answer would be taken
            # for the next register. There an error ends the connection at once instead
            retries = 0 if self.transport == "rtu_over_tcp" else 1
            self._client = AsyncModbusTcpClient(
                self.host, port=self.port, framer=TRANSPORTS[self.transport], timeout=self.timeout, retries=retries, reconnect_delay=0
            )
            ok = await self._client.connect()
            if not ok:
                self._client.close()
                self._client = None
                raise ModbusError(f"keine Verbindung zu {self.host}:{self.port}")
            _harden(self._client)
        return self._client

    async def read(self, address: int, count: int) -> list[int]:
        async with self._lock:
            try:
                client = await self._ensure()
                if self.read_fc == 4:
                    rr = await client.read_input_registers(address, count=count, device_id=self.unit)
                else:
                    rr = await client.read_holding_registers(address, count=count, device_id=self.unit)
            except ModbusError:
                raise
            except Exception as exc:  # pymodbus raises ConnectionException, ModbusIOException, ...
                self.close()
                raise ModbusError(f"{self.host}:{self.port} Register {address}: {exc}") from exc
            if rr.isError():
                raise ModbusExceptionResponse(f"{self.host}:{self.port} Register {address}: {rr}")
            return list(rr.registers)

    async def write(self, address: int, values: Sequence[int]) -> None:
        async with self._lock:
            try:
                client = await self._ensure()
                if _write_guard is not None:
                    # cluster fencing, right before the write: only the proven leader writes
                    try:
                        await _write_guard()
                    except Exception as exc:
                        raise ModbusError(f"{self.host}:{self.port} Schreiben {address} gesperrt: {exc}") from exc
                # a hard deadline: the write ends (or its socket is reset) well inside a
                # successor's takeover pause (cluster.TAKEOVER_GRACE), whatever pymodbus does
                if len(values) == 1:
                    call = client.write_register(address, values[0], device_id=self.unit)
                else:
                    call = client.write_registers(address, list(values), device_id=self.unit)
                rr = await asyncio.wait_for(call, timeout=WRITE_DEADLINE)
            except ModbusError:
                raise
            except Exception as exc:
                self.close()
                raise ModbusError(f"{self.host}:{self.port} Schreiben {address}: {exc}") from exc
            if rr.isError():
                raise ModbusError(f"{self.host}:{self.port} Schreiben {address}: {rr}")

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # pragma: no cover
                pass
            self._client = None
