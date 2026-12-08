"""A small physical model of a PV site: two PV inverters, a battery, the house and
an electric car on the wallbox. Weather and household load are deterministic functions of
time (seeded per day), so the live simulator and seeded history tell the same story."""

from __future__ import annotations

import os

import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

LAT = 52.0
LON = 10.0
TZ = ZoneInfo("Europe/Berlin")

# (name, kWp, AC limit W)
# kWp and AC limit per generator: the two Sunny Boys and the PV inputs of the Sunny
# Tripower 8.0 SE (hybrid with the battery)
ARRAYS = {"sb30": (3.4, 3000.0), "sb40": (4.6, 4000.0), "stp80": (8.8, 8000.0)}
# how input A leans against input B over the day: >0 east (A strong in the morning),
# <0 west; 0 = both inputs face the same way
INPUT_TILT = {"sb30": 0.3, "sb40": 0.0, "stp80": -0.25}


def input_share(array: str, ts: float) -> float:
    """Share of an inverter's DC power on input A (the rest is input B)."""
    dt = datetime.fromtimestamp(ts, timezone.utc)
    solar_hour = dt.hour + dt.minute / 60 + 0.67  # 10 °E
    share = 0.5 + INPUT_TILT.get(array, 0.0) * (12.0 - solar_hour) / 4
    return max(0.1, min(0.9, share))


def sun_elevation(ts: float) -> float:
    """Solar elevation in degrees (NOAA approximation, good to ~1°)."""
    dt = datetime.fromtimestamp(ts, timezone.utc)
    doy = dt.timetuple().tm_yday
    hour = dt.hour + dt.minute / 60 + dt.second / 3600
    gamma = 2 * math.pi / 365 * (doy - 1 + (hour - 12) / 24)
    decl = (
        0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma) + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma)
    )
    eqtime = 229.18 * (
        0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma)
    )
    tst = hour * 60 + eqtime + 4 * LON
    ha = math.radians(tst / 4 - 180)
    lat = math.radians(LAT)
    cos_zen = math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(ha)
    return 90 - math.degrees(math.acos(max(-1.0, min(1.0, cos_zen))))


def _day_rng(ts: float, salt: str) -> random.Random:
    day = datetime.fromtimestamp(ts, TZ).date().isoformat()
    return random.Random(f"{day}:{salt}")


def cloud_factor(ts: float) -> float:
    """0..1 share of clear-sky output, smooth within a day, different every day."""
    rng = _day_rng(ts, "cloud")
    month = datetime.fromtimestamp(ts, TZ).month
    sunny_bias = 0.35 + 0.35 * math.sin(math.pi * (month - 1) / 11)  # more sun in summer
    base = min(1.0, max(0.08, rng.betavariate(2 + 4 * sunny_bias, 2.2)))
    phases = [rng.uniform(0, 2 * math.pi) for _ in range(3)]
    amp = (1 - base) * 0.6
    t = ts / 3600
    wobble = sum(math.sin(t * f + p) for f, p in zip((0.9, 2.3, 5.1), phases)) / 3
    # short cloud passages
    passage = 1.0
    if base < 0.85:
        slot = int(ts // 120)
        r = random.Random(f"{slot}:passage").random()
        if r < 0.25 * (1 - base):
            passage = 0.45
    return max(0.03, min(1.0, base + amp * wobble)) * passage


def pv_power(ts: float, array: str) -> float:
    kwp, limit = ARRAYS[array]
    elev = sun_elevation(ts)
    if elev <= 0:
        return 0.0
    clear = 1000 * math.sin(math.radians(elev)) ** 1.15 * (1 - 0.15 * math.exp(-elev / 8))
    power = kwp * clear * 0.86 * cloud_factor(ts)
    return max(0.0, min(limit, power))


def house_load(ts: float) -> float:
    """Household consumption without the car, W."""
    local = datetime.fromtimestamp(ts, TZ)
    h = local.hour + local.minute / 60
    load = 220.0
    load += 90 if (int(ts // 60) % 50) < 18 else 0  # fridge/freezer cycles
    load += 450 * math.exp(-((h - 7.2) ** 2) / 0.6)  # breakfast
    load += 700 * math.exp(-((h - 12.4) ** 2) / 0.5)  # lunch
    load += 650 * math.exp(-((h - 18.8) ** 2) / 1.5)  # evening
    load += 150 if 18 <= h <= 23 else 0
    slot = int(ts // 300)
    r = random.Random(f"{slot}:appliance")
    if 8 <= h <= 21 and r.random() < 0.06:
        load += r.choice((1200, 2000, 2200))  # kettle, washing machine heater, oven
    load += random.Random(f"{int(ts // 15)}:noise").uniform(-40, 40)
    return max(120.0, load)


@dataclass
class Car:
    plugged: bool = False
    need_wh: float = 0.0
    max_a: float = 16.0
    phases: int = 3

    @staticmethod
    def _plan(ts: float) -> tuple[bool, float]:
        local = datetime.fromtimestamp(ts, TZ)
        rng = _day_rng(ts, "car")
        weekday = local.weekday() < 5
        drives = rng.random() < (0.6 if weekday else 0.4)
        # some days home by lunch (part time, errands), so summer surplus reaches the car
        arrive = rng.uniform(12.0, 19.0) if weekday else rng.uniform(10.0, 16.0)
        return drives, arrive

    def schedule(self, ts: float) -> None:
        """At home and plugged in except on driving days between 7:00 and the arrival; a
        new need for energy after each drive."""
        local = datetime.fromtimestamp(ts, TZ)
        h = local.hour + local.minute / 60
        drives, arrive = self._plan(ts)
        should = not (drives and 7.0 <= h < arrive)
        if should and not self.plugged:
            self.plugged = True
            self.need_wh = _day_rng(ts, "need").uniform(5000, 18000)
        elif not should and self.plugged:
            self.plugged = False
            self.need_wh = 0.0


@dataclass
class Wallbox:
    """ABB Terra AC behaviour, as far as the app relies on it."""

    hw_max_a: float = 16.0
    limit_a: float = 16.0  # 4100h as last written
    fallback_a: float = 16.0  # what the charger uses after a communication timeout
    comm_timeout_s: int = 60
    last_comm: float = 0.0
    session_stopped: bool = False
    session_wh: float = 0.0
    power_w: float = 0.0
    timed_out: bool = False
    # what the charger does after the communication timeout: "fallback" returns to
    # fallback_a, "keep" keeps the last written limit, "zero" pauses (0 A). ABB documents
    # none of them, so the controller is tested against all three
    timeout_behaviour: str = field(default_factory=lambda: os.environ.get("HELIO_SIM_WALLBOX_TIMEOUT", "fallback"))
    # firmware 1.8+: fallback limit writable (4109h) and readable (4024h); older firmware
    # answers both with Exception 02
    has_fallback_register: bool = True
    # a charger that accepts the 4106h write but keeps its old timeout (reported in the field)
    applies_timeout_write: bool = True

    def effective_limit(self, now: float) -> float:
        if self.last_comm and now - self.last_comm > self.comm_timeout_s and self.timeout_behaviour != "keep":
            self.timed_out = True
            if self.timeout_behaviour == "zero":
                return 0.0
            return min(self.fallback_a, self.hw_max_a)
        self.timed_out = False
        return min(self.limit_a, self.hw_max_a)


@dataclass
class Battery:
    capacity_wh: float = 10000.0  # a typical home battery
    soc: float = 45.0
    max_w: float = 5000.0
    min_soc: float = 5.0
    efficiency: float = 0.95
    hold: bool = False  # external setpoint 0 W (SMA 40151=802, 40149=0)

    def step(self, surplus_w: float, dt: float) -> tuple[float, float]:
        """Self-consumption logic: charge from surplus, cover deficits. Returns (charge_w, discharge_w)."""
        # the app only holds while the battery would discharge, so 0 W = no discharge
        if surplus_w > 0 and self.soc < 100:
            p = min(surplus_w, self.max_w, (100 - self.soc) / 100 * self.capacity_wh * 3600 / dt)
            self.soc = min(100.0, self.soc + p * dt / 3600 * self.efficiency / self.capacity_wh * 100)
            return p, 0.0
        if surplus_w < 0 and self.soc > self.min_soc and not self.hold:
            p = min(-surplus_w, self.max_w, (self.soc - self.min_soc) / 100 * self.capacity_wh * 3600 / dt)
            self.soc = max(self.min_soc, self.soc - p * dt / 3600 / self.capacity_wh * 100)
            return 0.0, p
        return 0.0, 0.0


@dataclass
class Site:
    battery: Battery = field(default_factory=Battery)
    wallbox: Wallbox = field(default_factory=Wallbox)
    car: Car = field(default_factory=Car)
    totals: dict[str, float] = field(
        default_factory=lambda: {
            "sb30": 9_850_000.0,
            "sb40": 13_120_000.0,
            "stp80": 120_000.0,
            "import": 6_430_000.0,
            "export": 11_270_000.0,
            "bat_charge": 3_910_000.0,
            "bat_discharge": 3_520_000.0,
        }
    )
    day_yield: dict[str, float] = field(default_factory=lambda: {a: 0.0 for a in ARRAYS})
    day: str = ""
    now: dict[str, float] = field(default_factory=dict)

    def step(self, ts: float, dt: float) -> dict[str, float]:
        today = datetime.fromtimestamp(ts, TZ).date().isoformat()
        if today != self.day:
            self.day = today
            self.day_yield = {a: 0.0 for a in ARRAYS}
        pv = {a: pv_power(ts, a) for a in ARRAYS}
        house = house_load(ts)
        self.car.schedule(ts)
        wb = self.wallbox
        if not self.car.plugged:
            wb.session_wh = 0.0
            wb.session_stopped = False
        limit = wb.effective_limit(ts)
        ev = 0.0
        if self.car.plugged and self.car.need_wh > 0 and not wb.session_stopped and limit >= 6:
            amps = min(limit, self.car.max_a)
            ev = amps * 230 * self.car.phases
            ev = min(ev, self.car.need_wh * 3600 / dt)
            self.car.need_wh -= ev * dt / 3600
            wb.session_wh += ev * dt / 3600
        wb.power_w = ev
        pv_total = sum(pv.values())
        charge, discharge = self.battery.step(pv_total - house - ev, dt)
        grid = house + ev + charge - pv_total - discharge
        imp, exp = max(0.0, grid), max(0.0, -grid)
        for a, p in pv.items():
            self.totals[a] += p * dt / 3600
            self.day_yield[a] += p * dt / 3600
        self.totals["import"] += imp * dt / 3600
        self.totals["export"] += exp * dt / 3600
        self.totals["bat_charge"] += charge * dt / 3600
        self.totals["bat_discharge"] += discharge * dt / 3600
        self.now = {
            **pv,
            "pv": pv_total,
            "house": house,
            "ev": ev,
            "charge": charge,
            "discharge": discharge,
            "import": imp,
            "export": exp,
            "soc": self.battery.soc,
        }
        return self.now
