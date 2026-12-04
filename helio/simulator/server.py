"""Modbus TCP servers for the simulated devices.

    python -m helio.simulator [--host 0.0.0.0] [--base-port 1502]

Ports (base 1502): 1502 Sunny Boy 3.0, 1503 Sunny Boy 4.0, 1504 Sunny Tripower 8.0 SE (PV und Batterie)
(with the grid values of the Sunny Home Manager), 1505 ABB Terra AC.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import struct
import time
from typing import Callable

from .model import Site, input_share

log = logging.getLogger("helio.simulator")


def u32(v: float) -> list[int]:
    v = int(v) & 0xFFFFFFFF
    return [v >> 16, v & 0xFFFF]


def s32(v: float) -> list[int]:
    return u32(int(v) & 0xFFFFFFFF)


def u64(v: float) -> list[int]:
    v = int(v) & 0xFFFFFFFFFFFFFFFF
    return [(v >> 48) & 0xFFFF, (v >> 32) & 0xFFFF, (v >> 16) & 0xFFFF, v & 0xFFFF]


def put_input(bank: "RegisterBank", power_w: float, volts: float, reg_p: int, reg_u: int, reg_i: int) -> None:
    """One PV input: power W, voltage 0.01 V, current mA."""
    bank.put(reg_p, s32(power_w))
    bank.put(reg_u, s32(volts * 100))
    bank.put(reg_i, s32(power_w / volts * 1000))


class RegisterBank:
    def __init__(self, on_write: Callable[[int, list[int]], None] | None = None, on_access: Callable[[], None] | None = None):
        self.regs: dict[int, int] = {}
        self.writable: set[int] = set()
        self.on_write = on_write
        self.on_access = on_access

    def put(self, address: int, words: list[int]) -> None:
        for i, w in enumerate(words):
            self.regs[address + i] = w & 0xFFFF


class ModbusTcpSimServer:
    """Minimal Modbus TCP server: FC 3, 4 (read), 6, 16 (write)."""

    def __init__(self, bank: RegisterBank):
        self.bank = bank

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                header = await reader.readexactly(7)
                tid, pid, length, unit = struct.unpack(">HHHB", header)
                pdu = await reader.readexactly(length - 1)
                resp = self.process(pdu)
                writer.write(struct.pack(">HHHB", tid, pid, len(resp) + 1, unit) + resp)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def process(self, pdu: bytes) -> bytes:
        fc = pdu[0]
        bank = self.bank
        if bank.on_access:
            bank.on_access()
        try:
            if fc in (3, 4):
                addr, count = struct.unpack(">HH", pdu[1:5])
                words = [bank.regs[a] for a in range(addr, addr + count)]
                return bytes([fc, count * 2]) + struct.pack(f">{count}H", *words)
            if fc == 6:
                addr, value = struct.unpack(">HH", pdu[1:5])
                self._write(addr, [value])
                return pdu[:5]
            if fc == 16:
                addr, count, _ = struct.unpack(">HHB", pdu[1:6])
                values = list(struct.unpack(f">{count}H", pdu[6 : 6 + count * 2]))
                self._write(addr, values)
                return pdu[:5]
            return bytes([fc | 0x80, 1])
        except KeyError:
            return bytes([fc | 0x80, 2])
        except ValueError:
            return bytes([fc | 0x80, 3])

    def _write(self, addr: int, values: list[int]) -> None:
        if addr not in self.bank.writable:
            raise KeyError(addr)
        self.bank.put(addr, values)
        if self.bank.on_write:
            self.bank.on_write(addr, values)


class Simulator:
    def __init__(self, site: Site | None = None):
        self.site = site or Site()
        wb = self.site.wallbox
        self.inverters = {"sb30": RegisterBank(), "sb40": RegisterBank()}
        self.storage = RegisterBank(on_write=self._storage_write)
        self.wallbox = RegisterBank(on_write=self._wallbox_write, on_access=self._wallbox_access)
        self.storage.writable = {40149, 40150, 40151, 40152}
        self.wallbox.writable = {0x4100, 0x4101, 0x4103, 0x4105, 0x4106, 0x4109}
        self.storage.put(40151, u32(803))
        self.storage.put(40149, s32(0))
        self.wallbox.put(0x4100, u32(wb.limit_a * 1000))
        self.wallbox.put(0x4103, [0])
        self.wallbox.put(0x4105, [0])
        self.wallbox.put(0x4106, [wb.comm_timeout_s])
        self.update(time.time(), 0.0)

    # --- writes -------------------------------------------------------------------------
    def _storage_write(self, addr: int, values: list[int]) -> None:
        mode = (self.storage.regs[40151] << 16) | self.storage.regs[40152]
        self.site.battery.hold = mode == 802

    def _wallbox_access(self) -> None:
        self.site.wallbox.last_comm = time.time()

    def _wallbox_write(self, addr: int, values: list[int]) -> None:
        wb = self.site.wallbox
        if addr in (0x4100, 0x4101):
            wb.limit_a = ((self.wallbox.regs[0x4100] << 16) | self.wallbox.regs[0x4101]) / 1000
        elif addr == 0x4105:
            wb.session_stopped = values[0] == 1
        elif addr == 0x4106:
            if not 10 <= values[0] <= 65535:
                raise ValueError(values[0])
            if wb.applies_timeout_write:
                wb.comm_timeout_s = values[0]
        elif addr == 0x4109:
            if not wb.has_fallback_register:
                raise KeyError(addr)
            if not 0 <= values[0] <= 32:
                raise ValueError(values[0])
            wb.fallback_a = float(values[0])

    # --- model -> registers -------------------------------------------------------------
    def update(self, ts: float, dt: float) -> None:
        site = self.site
        now = site.step(ts, dt) if dt > 0 else site.now or site.step(ts, 1.0)
        for name, bank in self.inverters.items():
            p = now[name]
            bank.put(30201, u32(307))
            bank.put(30005, u32(1900000000 + (30 if name == "sb30" else 40)))
            bank.put(30529, u32(site.totals[name]))
            bank.put(30535, u32(site.day_yield[name]))
            if p > 0:
                share = input_share(name, ts)
                bank.put(30775, s32(p))
                put_input(bank, p * share / 0.97, 340 + p / 100, 30773, 30771, 30769)
                put_input(bank, p * (1 - share) / 0.97, 330 + p / 100, 30961, 30959, 30957)
            else:  # SMA reports NaN at night
                for reg in (30775, 30773, 30961, 30771, 30959, 30769, 30957):
                    bank.put(reg, [0x8000, 0])
            bank.put(30783, u32(23000 + (p / 40)))
            bank.put(30803, u32(5000))
            bank.put(30953, s32(150 + p / 25))
            # grid values of the Sunny Home Manager, relayed by both Sunny Boys
            bank.put(30865, s32(now["import"]))
            bank.put(30867, s32(now["export"]))
            bank.put(30581, u32(site.totals["import"]))
            bank.put(30583, u32(site.totals["export"]))
        # the storage bank is the Sunny Tripower 8.0 SE: PV inputs, battery, AC output
        b = self.storage
        p = now["stp80"]
        ac = p + now["discharge"] - now["charge"]
        b.put(30201, u32(307))
        b.put(30005, u32(3000000003 % 4_000_000_000))
        b.put(30529, u32(site.totals["stp80"]))
        b.put(30535, u32(site.day_yield["stp80"]))
        if p > 0:
            share = input_share("stp80", ts)
            put_input(b, p * share, 520 + p / 100, 30773, 30771, 30769)
            put_input(b, p * (1 - share), 510 + p / 100, 30961, 30959, 30957)
        else:
            for reg in (30773, 30961, 30771, 30959, 30769, 30957):
                b.put(reg, [0x8000, 0])
        b.put(30775, s32(ac) if abs(ac) > 1 else [0x8000, 0])
        b.put(31253, u32(23000 + ac / 80))
        b.put(30803, u32(5000))
        b.put(30955, u32(2292 if now["charge"] > 0 else 2293 if now["discharge"] > 0 else 2291))
        b.put(30845, u32(round(now["soc"])))
        b.put(31393, u32(now["charge"]))
        b.put(31395, u32(now["discharge"]))
        b.put(30851, u32(39000 + now["soc"] * 20))
        b.put(30843, s32((now["discharge"] - now["charge"]) / 3.9))
        b.put(30849, s32(210))
        b.put(30865, s32(now["import"]))
        b.put(30867, s32(now["export"]))
        b.put(30581, u32(site.totals["import"]))
        b.put(30583, u32(site.totals["export"]))
        wb = site.wallbox
        w = self.wallbox
        if not site.car.plugged:
            state, lock = 0, 0x0001
        elif wb.power_w > 0:
            state, lock = 4, 0x0111
        elif wb.session_stopped or site.car.need_wh <= 0:
            state, lock = 2, 0x0111
        else:
            state, lock = 3, 0x0111  # paused (limit below 6 A)
        amps = wb.power_w / 230 / site.car.phases if wb.power_w else 0.0
        limit = wb.effective_limit(ts)
        below = 0x80 if (wb.power_w > 0 and amps + 0.5 < limit) else 0
        w.put(0x4000, [0x1234, 0x5678, 0x9ABC, 0xDEF0])
        w.put(0x4004, [0x0108, 0x0000])
        w.put(0x4006, u32(wb.hw_max_a * 1000))
        w.put(0x4008, u32(0))
        w.put(0x400A, u32(lock))
        w.put(0x400C, [0, ((state | below) << 8)])
        w.put(0x400E, u32(limit * 1000))
        for i in range(3):
            w.put(0x4010 + 2 * i, u32(amps * 1000))
            w.put(0x4016 + 2 * i, u32(2300 + i * 3))
        w.put(0x401C, u32(wb.power_w))
        w.put(0x401E, u32(wb.session_wh))
        w.put(0x4020, [wb.comm_timeout_s])
        if wb.has_fallback_register:
            w.put(0x4024, [int(wb.fallback_a)])
        else:
            w.regs.pop(0x4024, None)


def crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return struct.pack("<H", crc)


class ModbusRtuOverTcpSimServer(ModbusTcpSimServer):
    """RTU frames (unit, PDU, CRC) over a TCP socket, like the RS485 gateway at the
    wallbox (port 8080 at the site)."""

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                head = await reader.readexactly(2)
                unit, fc = head
                if fc in (3, 4, 6):
                    rest = await reader.readexactly(6)
                elif fc == 16:
                    fixed = await reader.readexactly(5)
                    rest = fixed + await reader.readexactly(fixed[4] + 2)
                else:
                    break
                frame = head + rest
                if crc16(frame[:-2]) != frame[-2:]:
                    continue  # a real slave stays silent on a bad CRC
                resp = bytes([unit]) + self.process(frame[1:-2])
                writer.write(resp + crc16(resp))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


async def run(host: str, base_port: int) -> None:
    sim = Simulator()
    banks = [sim.inverters["sb30"], sim.inverters["sb40"], sim.storage, sim.wallbox]
    servers = []
    for i, bank in enumerate(banks):
        handler = ModbusRtuOverTcpSimServer if bank is sim.wallbox else ModbusTcpSimServer
        server = await asyncio.start_server(handler(bank).handle, host, base_port + i)
        servers.append(server)
    log.info("Simulator lauscht auf %s:%d-%d", host, base_port, base_port + len(banks) - 1)
    last = time.time()
    while True:
        await asyncio.sleep(1.0)
        now = time.time()
        sim.update(now, now - last)
        last = now


def main() -> None:
    parser = argparse.ArgumentParser(description="Helio Geräte-Simulator (Modbus TCP, Wallbox RTU over TCP)")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--base-port", type=int, default=1502)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(run(args.host, args.base_port))


if __name__ == "__main__":
    main()
