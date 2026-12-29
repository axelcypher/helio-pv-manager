"""Charging control: on/off and current of the wallbox from the PV surplus.

Failsafe design ("die Säule läuft ohne die App weiter wie bisher"):
- The app never stops a charging session (4105h); it pauses by writing a current limit
  below 6 A, which the charger treats as Pause, and resumes by writing >= 6 A.
- Whenever no car is plugged in, and on every shutdown, the limit goes back to the
  fallback current (default 16 A = what the wallbox did before the app).
- The communication timeout (4106h) is set (and checked against the 4020h readback), and
  the limit is re-written as a heartbeat, so a charger that loses the app notices.
- From firmware 1.8 the Terra AC has a fallback limit (4109h, read back at 4024h): the current
  it uses after the timeout. The app writes the fallback current there, so a charger that
  loses the app charges with it, from a pause too. Older firmware has no such register.
- The fallback test in the UI checks both paths on the real charger: from a current (does
  the timeout itself pause the car? -> `timeout_safe`) and from a pause (does it charge again
  by itself? -> `fallback_verified`). It first reads back the timeout (and the fallback
  limit); if the charger did not take them, the test is invalid and changes nothing. Until
  then the app never pauses ("Nur PV" charges with the minimum current, "Aus" cannot be
  chosen) and sets the longest timeout (65535 s), so a crash leaves the last current (at
  least the minimum) in place. If the timeout itself pauses the car, the longest timeout stays.
- `safety_override` (set by the owner in the UI) allows pausing and "Aus" without a passed
  test. Knowingly accepted: a crash during a pause leaves the car paused until Helio runs
  again. The test results themselves are not touched.
- Every write needs HELIO_CONTROL and the device's own `allow_writes`.
- The car's state of charge (helio-obd adapter) can end or force a charge: "laden bis"
  (`car_target_soc`) pauses once the car reached it, until it is unplugged; "mindestens"
  (`car_min_soc`) charges with the highest current below it, in every mode but "Aus". Only a
  value measured after the car was plugged in counts (an older one may be from before a
  drive). Without such a value the mode alone decides, exactly as without an adapter. The
  target pause is a pause like any other: without a passed fallback test (or the override)
  the car keeps charging slowly.
- The battery hold (SMA external setpoint) is stored in the database; a hold left behind by
  a crash is released on the next start, and a failed release is retried every poll.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .cluster import NotLeader
from .db import Database
from .devices import AbbTerraAC, SmaStorage

log = logging.getLogger(__name__)

MODES = {
    "off": "Aus",
    "pv": "Nur Sonnenstrom",
    "minpv": "Sonne + etwas Netz",
    "now": "Schnell laden",
}

SMA_REG_CTRL = 40151  # U32 802 = Steuerung über Kommunikation aktiv, 803 = inaktiv
SMA_REG_SETPOINT = 40149  # S32 Wirkleistungsvorgabe W
SAFE_TIMEOUT_S = 65535  # longest ABB communication timeout, used until the test proved the short one safe
# the adapter's clock (NTP) against ours: a value measured this much before the plug-in still counts
CAR_SOC_SKEW_S = 120
# the wallbox unreachable this long: an unplug may have gone unnoticed, the car rules start afresh
CAR_FORGET_OFFLINE_S = 120
# a cycling appliance (oven, hob) takes the surplus away for seconds at a time: a dip up to this
# long only halts the start delay, a longer one restarts it. So do dips that add up to more than
# half the delay: then there is no real surplus
START_DIP_S = 30
# a car that was charging goes on after an outage of the wallbox (or a failed write) up to this long
RESUME_S = 60
# the wallbox takes no setpoint for this long: tell the owner
WRITE_FAIL_REPORT_S = 150
# Helio's own cluster blocks the writes (no synchronous standby) this long: a weekly restart of a
# database node takes about 4 minutes and is no news
BLOCKED_REPORT_S = 600
# "mindestens" charges from the grid, so it needs a recent state of charge: the adapter reports
# every few seconds to minutes while the car charges
CAR_SOC_MAX_AGE_S = 15 * 60
# after a charge ended the battery must be this far above its limits before the next one starts
RESTART_SOC_MARGIN = 5.0


def de(value: float, digits: int = 1) -> str:
    """German number format for texts the family reads: 6,0 A, 11,0 kW."""
    return f"{value:.{digits}f}".replace(".", ",")


HOLD_REFRESH_S = 60  # SMA drops an external setpoint that is not renewed
HOLD_RETRY_S = 15  # faster while the battery discharges despite the hold


def device_identity(conf: dict[str, Any] | None) -> str | None:
    """Fingerprint of a charger connection; a test result is only valid for the same one."""
    if not conf:
        return None
    return f"{conf.get('host')}:{conf.get('port')}/{conf.get('unit', 1)}/{conf.get('transport') or 'tcp'}/{conf.get('register_map') or 'abb_v1.7'}"


def _same_device(conf: dict[str, Any], identity: str | None) -> bool:
    # identity None: a charger without connection data (tests); the flags alone count
    return identity is None or conf.get("fallback_device") == identity


def effective_timeout(conf: dict[str, Any], identity: str | None = None) -> int:
    """The configured timeout only when the test proved it safe on this very charger."""
    if conf.get("timeout_safe") is True and _same_device(conf, identity):
        return int(conf["comm_timeout_s"])
    return SAFE_TIMEOUT_S


def fallback_verified(conf: dict[str, Any], identity: str | None = None) -> bool:
    """Pausing is allowed only after the fallback test passed on this very charger (not on
    the simulator or another address)."""
    return bool(conf.get("fallback_verified")) and _same_device(conf, identity)


def pause_allowed(conf: dict[str, Any], identity: str | None = None) -> bool:
    """May the app pause the car (and offer "Aus")? After a passed fallback test, or when the
    owner deliberately overrode the safety mode."""
    return fallback_verified(conf, identity) or bool(conf.get("safety_override"))


@dataclass
class ControlState:
    mode: str = "pv"
    phase: str = "idle"  # idle | waiting | charging | paused | fallback | disabled | test
    target_a: float | None = None
    written_a: float | None = None
    available_w: float = 0.0
    reason: str = ""
    last_write: float = 0.0
    timeout_set: bool = False
    surplus_since: float | None = None
    deficit_since: float | None = None
    dip_since: float | None = None  # short dip of the surplus during the start delay
    dip_total: float = 0.0  # all dips of this start delay, s
    resume_since: float | None = None  # when an outage interrupted a charge
    charge_ended: bool = False  # the surplus ended a charge; the next one needs RESTART_SOC_MARGIN
    write_failing_since: float | None = None
    write_blocked: bool = False  # that failure comes from Helio's own cluster, not from the wallbox
    write_failure_told: bool = False
    storage_hold: bool = False
    test: dict[str, Any] | None = None
    mismatch_count: int = 0
    fallback_detected: bool = False
    pause_blocked: bool = False
    storage_error: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    # car state of charge rules (helio-obd): when the car was plugged in, the target that was
    # reached in this plug-in (None = not reached), and whether the minimum rule is charging
    plugged_since: float | None = None
    car_target_reached: float | None = None
    car_min_active: bool = False
    car_min_done: bool = False  # the minimum was reached once in this plug-in (hysteresis)
    car_marked: str | None = None  # id of the car proven to be at the wallbox in this plug-in
    car_candidate: tuple[Any, float, float] | None = None  # (id, soc, session_wh) when first marked
    session_wh: float | None = None
    unreachable_since: float | None = None
    ev_w: float = 0.0
    car: dict[str, Any] | None = None

    def forget_start(self) -> None:
        """The start delay begins afresh."""
        self.surplus_since = self.dip_since = None
        self.dip_total = 0.0

    def forget_car(self) -> None:
        """A new plug-in (or one Helio may have missed): decide the car rules afresh."""
        self.plugged_since = self.car_target_reached = self.car_marked = self.session_wh = self.car = None
        self.car_candidate = None
        self.car_min_active = self.car_min_done = self.charge_ended = False
        self.resume_since = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "mode_text": MODES.get(self.mode, self.mode),
            "phase": self.phase,
            "target_a": self.target_a,
            "written_a": self.written_a,
            "available_w": round(self.available_w),
            "reason": self.reason,
            "storage_hold": self.storage_hold,
            "test": self.test,
            "fallback_detected": self.fallback_detected,
            "pause_blocked": self.pause_blocked,
            "storage_error": self.storage_error,
            # the car the rules looked at: name, soc, estimated, valid (measured since plug-in),
            # rule ("target", "min" or None); None without a plugged car with an adapter
            "car": self.car,
        }


def battery_allowed(soc: float | None, conf: dict[str, Any], holding: bool = False) -> bool:
    """Battery may feed the car; 2 % hysteresis while the hold is active."""
    margin = 2.0 if holding else 0.0
    return bool(conf["battery_for_car"]) and soc is not None and soc > float(conf["battery_min_soc"]) + margin


def surplus_for_car(snap: dict[str, Any], conf: dict[str, Any], soc_margin: float = 0.0) -> float:
    """Power the car may use, W: PV minus the house, minus what the battery should get
    first, plus what the battery may give to the car. soc_margin: how far above its limits
    the battery must be (never more than full)."""
    house = max(0.0, snap["load_w"] - snap["ev_w"])
    available = snap["pv_w"] - house
    soc = snap.get("soc")
    if soc is not None and soc < max(conf["battery_priority_soc"], min(100.0, conf["battery_priority_soc"] + soc_margin)):
        available -= conf["bat_max_charge_w"]
    if battery_allowed(soc, conf) and (soc >= 100 or soc >= float(conf["battery_min_soc"]) + soc_margin):
        available += conf["bat_max_discharge_w"]
    return available


def target_current(snap: dict[str, Any], conf: dict[str, Any], st: ControlState, now: float) -> tuple[float, str, str]:
    """Returns (amps, phase, reason). 0 A = pause."""
    mode = conf["mode"]
    min_a, max_a = float(conf["min_a"]), float(conf["max_a"])
    per_amp = conf["voltage"] * conf["phases"]
    if st.phase == "charging":
        st.charge_ended = False
    available = surplus_for_car(snap, conf, RESTART_SOC_MARGIN if st.charge_ended else 0.0)
    st.available_w = available
    amps = math.floor(available / per_amp) if per_amp else 0
    if mode == "off":
        st.forget_start()
        return 0.0, "paused", "Laden ausgeschaltet"
    if mode == "now":
        return max_a, "charging", "Sofortladen"
    if mode == "minpv":
        st.forget_start()
        st.deficit_since = None
        return float(max(min_a, min(max_a, amps))), "charging", (
            f"Mindeststrom + {max(0, amps - min_a):.0f} A PV" if amps > min_a else "Mindeststrom"
        )
    # pv only, with start/stop delays against clouds
    charging = st.phase == "charging"
    if st.phase == "fallback" and st.resume_since is not None and 0 <= now - st.resume_since <= RESUME_S:
        # back after a short outage: no new start delay, and a running stop delay goes on. Too
        # little sun that shows only now has lasted for an unknown time: that pauses at once
        charging = amps >= min_a or st.deficit_since is not None
    if charging:
        st.dip_since = None  # a dip from before the charge must not cut the stop delay short
    if amps >= min_a:
        st.deficit_since = None
        if charging:
            return float(min(max_a, amps)), "charging", f"PV-Überschuss {available:.0f} W"
        if st.dip_since is not None and st.surplus_since is not None:
            dip = now - st.dip_since
            st.dip_total += dip
            if dip > START_DIP_S or st.dip_total > conf["start_delay_s"] / 2:
                st.forget_start()
            else:
                st.surplus_since += dip  # the dip itself does not count as waiting time
        st.dip_since = None
        if st.surplus_since is None:
            st.forget_start()
            st.surplus_since = now
        waited = now - st.surplus_since
        if waited >= conf["start_delay_s"]:
            return float(min(max_a, amps)), "charging", f"PV-Überschuss {available:.0f} W"
        return 0.0, "waiting", f"Überschuss reicht, Start in {conf['start_delay_s'] - waited:.0f} s"
    # only a delay that is running can be halted, not one left from before a charge
    if st.surplus_since is not None and (st.phase == "waiting" or st.dip_since is not None):
        if st.dip_since is None:
            st.dip_since = now
        if now - st.dip_since <= START_DIP_S:
            return 0.0, "waiting", "Gerade zu wenig Sonne übrig, der Start verschiebt sich kurz"
    st.forget_start()
    if charging:
        if st.deficit_since is None:
            st.deficit_since = now
        waited = now - st.deficit_since
        if waited < conf["stop_delay_s"]:
            return min_a, "charging", f"Überschuss zu gering, Pause in {conf['stop_delay_s'] - waited:.0f} s"
    if charging or st.resume_since is not None:
        st.charge_ended = True
    need = min_a * per_amp
    return 0.0, "paused", f"Warte auf PV-Überschuss ({max(0, available):.0f} von {need:.0f} W)"


def car_for_control(vehicles: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """The car at the wallbox: the one marked `at_wallbox`, else the only car with an adapter
    (a paused car sleeps, so it is not marked). With several cars and none marked: none."""
    vehicles = vehicles or []
    marked = [v for v in vehicles if v.get("at_wallbox")]
    if len(marked) == 1:
        return marked[0]
    return vehicles[0] if len(vehicles) == 1 else None


def car_soc_valid(car: dict[str, Any] | None, plugged_since: float | None, now: float | None = None) -> bool:
    """A state of charge measured since the car was plugged in; an older one can be from
    before a drive (the adapter only reports in the home WLAN). A time in the future (the
    adapter's clock is wrong) does not count either."""
    if car is None or plugged_since is None:
        return False
    soc, measured = car.get("soc"), car.get("soc_time")
    if not _finite(soc) or not _finite(measured) or not 0 <= float(soc) <= 100:
        return False
    if now is not None and measured > now + CAR_SOC_SKEW_S:
        return False
    return measured >= plugged_since - CAR_SOC_SKEW_S


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


CAR_PROOF_RISE = 2.0  # rise of the car's state of charge, %, that proves it charges here
CAR_MIN_HYST = 2.0  # once the minimum was reached, it starts again only this far below


def _prove_car(car: dict[str, Any] | None, soc: float | None, st: ControlState) -> None:
    """`at_wallbox` is a guess (the wallbox charges and exactly one adapter is awake): an awake
    car in the driveway would be marked while another car charges. A car counts as proven at
    the wallbox only when, while marked, its state of charge rose by at least 1 % and the
    wallbox's session energy grew (CAR_PROOF_RISE, 2 % so an estimate's jitter is not enough). Another car marked later withdraws the proof."""
    if car is None or not car.get("at_wallbox"):
        return
    cid = car.get("id")
    if st.car_marked is not None and st.car_marked != cid:
        st.car_marked, st.car_candidate = None, None
    if st.car_marked == cid or soc is None:
        return
    session = st.session_wh if st.session_wh is not None else 0.0
    cand = st.car_candidate
    if cand is None or cand[0] != cid or soc < cand[1]:
        st.car_candidate = (cid, soc, session)
    elif soc >= cand[1] + CAR_PROOF_RISE and (session > cand[2] or (st.session_wh is None and st.ev_w > 500)):
        st.car_marked = cid


def car_rule(car: dict[str, Any] | None, conf: dict[str, Any], st: ControlState, now: float | None = None) -> str | None:
    """Which car rule decides now: "target" (reached "laden bis", stays until unplugged or the
    target is changed), "min" (below "mindestens", until reached) or None (the mode decides).

    The target pauses only a car that was marked at the wallbox (`at_wallbox`) in this
    plug-in: the only car with an adapter may be parked next to a guest car that charges.
    The minimum only raises the current, so the only car counts for it unmarked as well."""
    target = float(conf.get("car_target_soc", 100))
    minimum = float(conf.get("car_min_soc", 0))
    valid = car_soc_valid(car, st.plugged_since, now)
    soc = float(car["soc"]) if valid and car is not None else None
    _prove_car(car, soc, st)
    if st.car_target_reached is not None and st.car_target_reached != target:
        st.car_target_reached = None  # another target: decide again
    marked = car is not None and st.car_marked is not None and car.get("id") == st.car_marked
    if soc is not None and marked and target < 100 and soc >= target:
        st.car_target_reached = target
    if st.car_target_reached is not None:
        st.car_min_active = False
        return "target"
    if minimum <= 0:
        st.car_min_active = st.car_min_done = False
    elif soc is None or (now is not None and now - car["soc_time"] > CAR_SOC_MAX_AGE_S):
        st.car_min_active = False  # without a valid, recent value the mode decides
    else:
        if st.car_min_active and soc >= minimum:
            st.car_min_active, st.car_min_done = False, True
        elif not st.car_min_active:
            st.car_min_active = soc < minimum - (CAR_MIN_HYST if st.car_min_done else 0.0)
    return "min" if st.car_min_active else None


class ChargeController:
    def __init__(
        self,
        get_conf: Callable[[], dict[str, Any]],
        emit: Callable[..., Awaitable[None]] | None = None,
        db: Database | None = None,
        on_fallback_result: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.get_conf = get_conf
        self.emit = emit
        self.db = db
        self.on_fallback_result = on_fallback_result
        self.state = ControlState()
        self.wallbox: AbbTerraAC | None = None
        self.storage: SmaStorage | None = None
        self.enabled = True
        self._test_task: asyncio.Task | None = None
        self.silence_wallbox_until = 0.0  # fallback test: no traffic to the wallbox
        self.timeout_mismatch = 0
        self.fallback_mismatch = 0
        self.hold_written_at = 0.0
        self.hold_ineffective = False
        self.hold_discharge_ticks = 0
        # the battery hold is stored with the address of the storage that was held, so a hold
        # from the simulator is never "released" on the real storage
        self.hold_device = self._persisted_hold()
        self.state.storage_hold = self.hold_device is not None

    # --- persistence of the battery hold ------------------------------------------------
    def _persisted_hold(self) -> str | None:
        if self.db is None:
            return None
        row = self.db.one("SELECT value FROM meta WHERE key='storage_hold'")
        value = row["value"] if row else ""
        return value if value not in ("", "0") else None

    def _storage_identity(self) -> str | None:
        if self.storage is None:
            return None
        c = self.storage.conf
        return f"{c.get('host')}:{c.get('port', 502)}/{c.get('unit', 3)}"

    def _persist_hold(self, hold: bool) -> None:
        self.hold_device = self._storage_identity() if hold else None
        self.state.storage_hold = hold
        if self.db is not None:
            self.db.execute(
                "INSERT INTO meta (key, value) VALUES ('storage_hold', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (self.hold_device or "",),
            )

    def wallbox_identity(self) -> str | None:
        return device_identity(getattr(self.wallbox, "conf", None)) if self.wallbox is not None else None

    def verified(self, conf: dict[str, Any]) -> bool:
        return fallback_verified(conf, self.wallbox_identity())

    def pause_allowed(self, conf: dict[str, Any]) -> bool:
        return pause_allowed(conf, self.wallbox_identity())

    def timeout_safe(self, conf: dict[str, Any]) -> bool | None:
        if not _same_device(conf, self.wallbox_identity()):
            return None
        return conf.get("timeout_safe")

    # the charger's own timeout before the app wrote one, written back on every restore so a
    # stopped app leaves the charger as it was (and not with 65535 s)
    def _original_timeout(self) -> int | None:
        ident = self.wallbox_identity()
        if self.db is None or ident is None:
            return None
        row = self.db.one("SELECT value FROM meta WHERE key=?", (f"wallbox_original_timeout:{ident}",))
        return int(row["value"]) if row else None

    def _remember_original_timeout(self, value: int) -> None:
        ident = self.wallbox_identity()
        if self.db is None or ident is None or not 10 <= value <= 65535 or self._original_timeout() is not None:
            return
        self.db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (f"wallbox_original_timeout:{ident}", str(value)))

    def wallbox_writable(self) -> bool:
        return self.enabled and self.wallbox is not None and self.wallbox.writes_allowed

    def storage_is_hybrid(self) -> bool:
        return getattr(self.storage, "kind", "") == "sma_hybrid"

    def storage_writable(self) -> bool:
        return self.enabled and self.storage is not None and self.storage.writes_allowed

    async def _safe_event(self, level: str, category: str, message: str) -> None:
        """An event that must never cost the current write of this round."""
        try:
            await self._event(level, category, message)
        except Exception as exc:  # noqa: BLE001
            log.warning("Ereignis %s nicht gespeichert: %s", category, exc)

    async def _event(self, level: str, category: str, message: str) -> None:
        if self.emit:
            await self.emit(level, category, message, device="wallbox")

    # --- control loop -------------------------------------------------------------------
    async def tick(self, snap: dict[str, Any], now: float | None = None) -> None:
        now = time.time() if now is None else now
        self._clock_set_back(now)
        conf = self.get_conf()
        self.state.mode = conf["mode"]
        try:
            await self._wallbox_tick(snap, conf, now)
        except Exception as exc:
            if self.state.phase == "waiting" and self.state.dip_since is None:
                self.state.dip_since = now  # a failed round counts as a dip, like an unreachable wallbox
            self._interrupted(now)
            self.state.phase, self.state.reason = "fallback", f"Schreiben fehlgeschlagen: {exc}"
            self.state.timeout_set = False
            log.warning("Ladesteuerung (Wallbox): %s", exc)
            await self._write_failed(exc, now, "Ladestrom-Vorgaben")
        try:
            await self._storage(snap, conf, now)
            if not self.hold_ineffective:
                self.state.storage_error = None
        except Exception as exc:
            self.state.storage_error = str(exc)
            log.warning("Ladesteuerung (Speicher): %s", exc)

    def _clock_set_back(self, now: float) -> None:
        """A remembered time in the future (the clock was set back) would hold its delay for the
        whole jump: the delay counts from now on instead, and heartbeat and hold are due."""
        st = self.state
        for name in ("surplus_since", "deficit_since", "dip_since", "resume_since", "plugged_since", "unreachable_since"):
            since = getattr(st, name)
            if since is not None and since > now:
                setattr(st, name, now)
        if st.last_write > now:
            st.last_write = 0.0
        if self.hold_written_at > now:
            self.hold_written_at = 0.0

    def _interrupted(self, now: float) -> None:
        """An outage while the car charges: the first round of it counts."""
        if self.state.phase == "charging" and self.state.resume_since is None:
            self.state.resume_since = now

    async def _write_failed(self, exc: Exception, now: float, what: str) -> None:
        """Reports a wallbox that answers but takes no setpoint, or writes that Helio's own
        cluster blocks for long, once per outage."""
        st = self.state
        blocked = isinstance(exc.__cause__, NotLeader)
        if st.write_failing_since is None or now < st.write_failing_since or blocked != st.write_blocked:
            st.write_failing_since, st.write_blocked = now, blocked
        limit = BLOCKED_REPORT_S if blocked else WRITE_FAIL_REPORT_S
        if st.write_failure_told or now - st.write_failing_since < limit:
            return
        st.write_failure_told = True
        if blocked:
            text = f"Helio sperrt seit über {limit // 60} Minuten die Steuerung der Wallbox ({exc.__cause__}), sie behält die letzte Vorgabe"
        else:
            text = f"Wallbox nimmt seit über {limit // 60} Minuten keine {what} von Helio an"
        await self._safe_event("warning", "control_fallback", text)

    async def _write_worked(self) -> None:
        st = self.state
        st.write_failing_since = None
        if st.write_failure_told:
            st.write_failure_told = False
            await self._safe_event("info", "control_fallback", "Wallbox nimmt wieder Vorgaben an")

    async def _wallbox_tick(self, snap: dict[str, Any], conf: dict[str, Any], now: float) -> None:
        st = self.state
        wb_values = snap.get("wallbox")
        if not self.wallbox_writable():
            st.forget_car()  # an unplug in the meantime would go unnoticed
            st.forget_start()
            st.phase = "disabled"
            if not self.enabled:
                st.reason = "Steuerung deaktiviert (nur Anzeige)"
            elif self.wallbox is None:
                st.reason = "Keine Wallbox konfiguriert"
            else:
                st.reason = "Schreibzugriff auf die Wallbox nicht freigegeben"
            return
        if st.test is not None or now < self.silence_wallbox_until:
            st.forget_car()
            st.forget_start()
            st.phase = "test"
            return
        if not wb_values:
            # a short dropout keeps the car rules; a longer one could hide an unplug
            if st.unreachable_since is None:
                st.unreachable_since = now
            elif now - st.unreachable_since > CAR_FORGET_OFFLINE_S:
                st.forget_car()
            if st.phase == "waiting" and st.dip_since is None:
                st.dip_since = now  # the surplus of that time is unknown: it counts as a dip
            self._interrupted(now)
            st.phase, st.reason = "fallback", "Wallbox nicht erreichbar"
            st.timeout_set = False
            return
        st.unreachable_since = None
        timeout_error: Exception | None = None
        timeout = effective_timeout(conf, self.wallbox_identity())
        readback = wb_values.get("comm_timeout_s")
        if not st.timeout_set and readback is not None:
            await asyncio.to_thread(self._remember_original_timeout, int(readback))
        differs = readback is not None and int(readback) != timeout
        self.timeout_mismatch = self.timeout_mismatch + 1 if differs else 0
        if not st.timeout_set or (differs and self.timeout_mismatch <= 3):
            # a charger that keeps reporting another value is not rewritten every poll
            try:
                await self.wallbox.set_comm_timeout(timeout)
                st.timeout_set = True
            except Exception as exc:  # noqa: BLE001 - never at the cost of the current itself
                st.timeout_set = False  # again next round
                timeout_error = exc
                log.warning("Timeout der Wallbox nicht geschrieben: %s", exc)
            if self.timeout_mismatch == 3:
                log.warning("Wallbox meldet dauerhaft Timeout %s statt %s s; kein weiteres Schreiben", readback, timeout)
        try:
            await self._ensure_fallback_limit(wb_values, conf)
        except Exception as exc:  # noqa: BLE001 - never at the cost of the current itself
            log.warning("Rückfallgrenze der Wallbox nicht geschrieben: %s", exc)
        st.pause_blocked = False
        rule = None
        if not wb_values.get("plugged"):
            target, phase, reason = float(conf["fallback_a"]), "idle", "Kein Fahrzeug, Rückfallstrom gesetzt"
            st.forget_start()
            st.deficit_since = None
            st.forget_car()
        else:
            session = wb_values.get("session_wh")
            if _finite(session) and st.session_wh is not None and session < st.session_wh - 1:
                st.forget_car()  # the charger started a new session: a re-plug Helio missed
            if st.plugged_since is None:
                st.plugged_since = now
            st.session_wh = float(session) if _finite(session) else st.session_wh
            reached_before = st.car_target_reached
            target, phase, reason, rule = self._car_or_mode(snap, conf, now)
            if target < float(conf["min_a"]) and not self.pause_allowed(conf):
                # without a proven fallback a pause could outlive a crash of the app
                target, phase = float(conf["min_a"]), "charging"
                st.pause_blocked = True
            if rule == "target" and reached_before is None:
                name = (st.car or {}).get("name") or "Das Auto"
                then = "lädt wegen des Sicherheitsmodus langsam weiter" if st.pause_blocked else "Laden pausiert bis zum Abstecken"
                await self._safe_event("info", "charge_target", f"{name} hat das Ziel erreicht (laden bis {float(conf['car_target_soc']):.0f} %), {then}")
        await self._check_readback(wb_values)
        if rule == "target" and st.pause_blocked:
            reason += ", lädt zur Sicherheit langsam weiter"
        elif st.pause_blocked or (phase == "charging" and st.deficit_since is not None and not self.pause_allowed(conf)):
            reason = "Sicherheitsmodus: zu wenig Sonne, lädt trotzdem langsam weiter (pausiert erst nach bestandenem Rückfalltest)"
            st.pause_blocked = True
        if target != st.written_a or now - st.last_write >= conf["heartbeat_s"]:
            await self.wallbox.set_current_limit(target)
            st.written_a, st.last_write = target, now
            if timeout_error is None:
                await self._write_worked()
        st.target_a, st.phase, st.reason, st.resume_since = target, phase, reason, None
        if timeout_error is not None:
            await self._write_failed(timeout_error, now, "Timeout-Vorgabe")

    def _car_or_mode(self, snap: dict[str, Any], conf: dict[str, Any], now: float) -> tuple[float, str, str, str | None]:
        """Target current with the car rules on top of the mode. "Aus" stays off."""
        st = self.state
        car = car_for_control(snap.get("vehicles"))
        st.ev_w = float(snap.get("ev_w") or 0)
        rule = car_rule(car, conf, st, now) if conf["mode"] != "off" else None
        valid = car_soc_valid(car, st.plugged_since, now)
        st.car = None if car is None else {
            "name": car.get("name") or "Auto",
            "soc": car.get("soc"),
            "estimated": bool(car.get("soc_estimated")),
            "valid": valid,
            "rule": rule,
            # the thresholds this decision used (the UI names them, not the slider's new value)
            "target_soc": st.car_target_reached if rule == "target" else None,
            "min_soc": float(conf.get("car_min_soc", 0)) if rule == "min" else None,
        }
        name = (car or {}).get("name") or "Das Auto"
        soc_txt = f"{'ca. ' if (car or {}).get('soc_estimated') else ''}{float(car['soc']):.0f} %" if valid and car else None
        if rule == "target":
            st.forget_start()
            st.deficit_since = None
            return 0.0, "paused", f"Ziel erreicht: {name} hat {soc_txt or 'das Ziel'} (laden bis {float(conf['car_target_soc']):.0f} %)", rule
        if rule == "min":
            st.forget_start()
            st.deficit_since = None
            return float(conf["max_a"]), "charging", f"Unter dem Mindest-Akkustand: lädt voll bis {float(conf['car_min_soc']):.0f} % ({name} hat {soc_txt or 'zu wenig'})", rule
        amps, phase, reason = target_current(snap, conf, st, now)
        return amps, phase, reason, None

    async def _ensure_fallback_limit(self, wb: dict[str, Any], conf: dict[str, Any]) -> None:
        """Firmware 1.8+: the charger's own fallback limit is the fallback current, so it charges
        on with it after a timeout. Written when it differs, at most three times in a row."""
        readback = wb.get("fallback_limit_a")
        if readback is None or not hasattr(self.wallbox, "set_fallback_limit"):
            return
        wanted = int(float(conf["fallback_a"]))
        if int(readback) == wanted:
            self.fallback_mismatch = 0
            return
        self.fallback_mismatch += 1
        if self.fallback_mismatch <= 3:
            await self.wallbox.set_fallback_limit(wanted)
        elif self.fallback_mismatch == 4:
            log.warning("Wallbox meldet dauerhaft Rückfallgrenze %s statt %s A; kein weiteres Schreiben", readback, wanted)

    async def _check_readback(self, wb: dict[str, Any]) -> None:
        """Detects a charger that ignores the app (e.g. fell back after a timeout)."""
        st = self.state
        limit = wb.get("current_limit_a")
        if st.written_a is None or limit is None:
            return
        expected = st.written_a if st.written_a >= 6 else 0.0
        if abs(limit - expected) > 1.0 and limit > expected:
            st.mismatch_count += 1
            if st.mismatch_count == 3 and not st.fallback_detected:
                st.fallback_detected = True
                await self._event("warning", "control_fallback", f"Wallbox nutzt {limit:.0f} A statt der vorgegebenen {expected:.0f} A (Rückfallbetrieb?)")
        else:
            if st.fallback_detected:
                await self._event("info", "control_fallback", "Wallbox folgt wieder der Ladesteuerung")
            st.mismatch_count = 0
            st.fallback_detected = False

    async def _storage(self, snap: dict[str, Any], conf: dict[str, Any], now: float | None = None) -> None:
        """Keeps the battery from discharging into the car when that is not allowed (or the
        SoC limit is reached), via the SMA external setpoint 0 W. Runs independently of the
        wallbox: without wallbox data, control or permission, a hold is released."""
        st = self.state
        if st.storage_hold and self.hold_device != self._storage_identity():
            # held on another device (removed, changed, or the simulator): nothing to release here
            if self.storage is None:
                raise RuntimeError(f"Batteriesperre auf {self.hold_device} noch aktiv, Speicher nicht mehr eingerichtet")
            log.warning("Batteriesperre von %s verworfen (anderer Speicher konfiguriert)", self.hold_device)
            await asyncio.to_thread(self._persist_hold, False)
        if self.storage is None:
            return
        # on a hybrid (Sunny Tripower SE) the external setpoint limits the whole AC output, PV
        # included: 0 W would cut its PV off, so the hold is only used on a pure storage inverter
        active = bool(conf.get("storage_control")) and self.storage_writable() and self.wallbox is not None and not self.storage_is_hybrid()
        wb = snap.get("wallbox")
        hold = False
        if active and wb and snap.get("storage") is not None:
            soc = snap.get("soc")
            car = snap["ev_w"] > 100
            would_discharge = snap["load_w"] > snap["pv_w"] + 50
            hold = car and would_discharge and not battery_allowed(soc, conf, st.storage_hold)
        now = time.time() if now is None else now
        if hold:
            discharging = float((snap.get("storage") or {}).get("discharge_w") or 0) > 100
            if st.storage_hold and discharging:
                self.hold_discharge_ticks += 1
            elif not discharging:
                self.hold_discharge_ticks = 0
            # renew the setpoint regularly (SMA falls back without it, and a restarted device
            # forgets it) and sooner while the battery still discharges
            due = HOLD_RETRY_S if self.hold_discharge_ticks else HOLD_REFRESH_S
            if not st.storage_hold or now - self.hold_written_at >= due:
                await self._write_hold()
                self.hold_written_at = now
            ineffective = self.hold_discharge_ticks >= 6
            if ineffective and not self.hold_ineffective:
                await self._event("warning", "storage", "Batteriesperre wirkt nicht: die Batterie entlädt trotzdem ins Auto")
            self.hold_ineffective = ineffective
            if ineffective:
                st.storage_error = f"Batteriesperre wirkt nicht: Batterie entlädt mit {de(snap['bat_discharge_w'] / 1000)} kW"
        elif st.storage_hold:
            await self._release_storage()
        if not hold:
            self.hold_discharge_ticks = 0
            self.hold_ineffective = False

    async def _write_hold(self) -> None:
        assert self.storage is not None
        await self.storage.conn.write(SMA_REG_SETPOINT, [0, 0])
        await self.storage.conn.write(SMA_REG_CTRL, [0, 802])
        await asyncio.to_thread(self._persist_hold, True)

    async def _release_storage(self) -> None:
        """Back to the storage's own control; the hold flag stays until the write worked.
        Only on a storage the app may write to (a hold can only come from such a one)."""
        assert self.storage is not None
        if not self.storage_writable():
            raise RuntimeError("Batteriesperre aktiv, aber Schreiben auf den Speicher nicht erlaubt")
        await self.storage.conn.write(SMA_REG_CTRL, [0, 803])
        await asyncio.to_thread(self._persist_hold, False)

    async def restore(self) -> None:
        """Back to "wie bisher": fallback current, battery released. Called on shutdown and
        before the devices are rebuilt."""
        conf = self.get_conf()
        if self.wallbox_writable() and self.state.test is None:
            for attempt in range(3):
                try:
                    await self.wallbox.set_current_limit(conf["fallback_a"])
                    self.state.written_a = conf["fallback_a"]
                    # the charger's own timeout only when the test proved a timeout harmless;
                    # otherwise 65535 s stays (a short timeout could pause the car)
                    original = await asyncio.to_thread(self._original_timeout) if self.timeout_safe(conf) is True else None
                    if original is not None:
                        await self.wallbox.set_comm_timeout(original)
                        self.state.timeout_set = False
                    break
                except Exception as exc:
                    self.wallbox.close()
                    log.warning("Rückstellung der Wallbox fehlgeschlagen (Versuch %d): %s", attempt + 1, exc)
                    await asyncio.sleep(0.5)
        if self.storage is not None and self.state.storage_hold and self.hold_device == self._storage_identity():
            for attempt in range(3):
                try:
                    await self._release_storage()
                    break
                except Exception as exc:
                    self.storage.close()
                    log.warning("Freigabe des Speichers fehlgeschlagen (Versuch %d): %s", attempt + 1, exc)
                    await asyncio.sleep(0.5)

    def test_running(self) -> bool:
        return self.state.test is not None or (self._test_task is not None and not self._test_task.done())

    async def cancel_test(self) -> None:
        """On shutdown: end a running test so its own restore runs before the final one."""
        if self._test_task is not None and not self._test_task.done():
            self._test_task.cancel()
            try:
                await self._test_task
            except (asyncio.CancelledError, Exception):
                pass
        # cancelled before its first step: nothing was written, the final restore may run
        self.state.test = None

    # --- Option B: short tests on the real charger, previous state restored ---------------
    def start_test(self, kind: str, amps: float | None, duration: int) -> dict[str, Any]:
        if not self.enabled:
            raise RuntimeError("Steuerung deaktiviert (HELIO_CONTROL=false): keine Schreibtests")
        if self.wallbox is None:
            raise RuntimeError("Keine Wallbox konfiguriert")
        if not self.wallbox.writes_allowed:
            raise RuntimeError("Schreibzugriff auf die Wallbox nicht freigegeben (Geräte-Einstellung)")
        if self._test_task and not self._test_task.done():
            raise RuntimeError("Ein Test läuft bereits")
        duration = max(10, min(600, int(duration)))
        self.state.test = {"kind": kind, "amps": amps, "duration": duration, "started": time.time(), "log": [], "result": None}
        self._test_task = asyncio.create_task(self._run_test(kind, amps, duration))
        return self.state.test

    async def _run_test(self, kind: str, amps: float | None, duration: int) -> None:
        test = self.state.test
        assert test is not None and self.wallbox is not None
        wb = self.wallbox
        previous_target = self.state.written_a

        def note(text: str) -> None:
            test["log"].append({"ts": time.time(), "text": text})

        before = None
        try:
            before = await wb.poll()
            note(f"Vorher: Grenze {de(before['current_limit_a'])} A, Zustand {before['state']}, Timeout {before['comm_timeout_s']} s")
            if kind == "current":
                await wb.set_current_limit(amps or 0)
                note(f"Stromgrenze {de(amps)} A geschrieben")
                end = time.time() + duration
                while time.time() < end:
                    await asyncio.sleep(5)
                    v = await wb.poll()
                    note(f"Grenze {de(v['current_limit_a'])} A, Leistung {v['power_w']} W, Zustand {v['state']}")
                test["result"] = "ok"
            elif kind == "fallback":
                await self._fallback_test(wb, before, test, note)
            else:
                raise ValueError(kind)
        except Exception as exc:
            note(f"Fehler: {exc}")
            test["result"] = f"Fehler: {exc}"
        finally:
            self.silence_wallbox_until = 0.0
            conf = self.get_conf()
            # the limit read before the test, else what the app wrote last, else the fallback
            if before and before.get("current_limit_a") is not None:
                restore_a = float(before["current_limit_a"])
            elif previous_target is not None:
                restore_a = previous_target
            else:
                restore_a = float(conf["fallback_a"])
            restore_timeout = before["comm_timeout_s"] if before and before.get("comm_timeout_s") else effective_timeout(conf, self.wallbox_identity())
            try:
                await wb.set_current_limit(restore_a)
                await wb.set_comm_timeout(restore_timeout)
                note(f"Zurückgestellt auf den Stand vorher: {de(restore_a)} A, Timeout {restore_timeout} s")
            except Exception as exc:
                note(f"Rückstellung fehlgeschlagen: {exc}")
            test["finished"] = time.time()
            self.state.history = ([dict(test)] + self.state.history)[:10]
            self.state.test = None
            self.state.written_a = None  # force a fresh write on the next tick
            self.state.timeout_set = False
            self.state.mismatch_count = 0
            self.state.fallback_detected = False

    def _report_fallback(self, fallback_verified: bool, timeout_safe: bool | None) -> None:
        if self.on_fallback_result:
            self.on_fallback_result({"fallback_verified": fallback_verified, "timeout_safe": timeout_safe, "fallback_device": self.wallbox_identity() or ""})

    async def _fallback_test(self, wb: AbbTerraAC, before: dict[str, Any], test: dict[str, Any], note) -> None:
        """Silent twice past the communication timeout, once from charging and once from a
        pause. Only valid when the charger demonstrably took the short timeout (and, from
        firmware 1.8, the fallback limit); otherwise the stored results are reset, because a
        silence shorter than the charger's real timeout proves nothing."""
        conf = self.get_conf()
        timeout = max(10, min(int(conf["comm_timeout_s"]), 60))
        probe = max(6.0, min(8.0, float(conf["max_a"])))
        fallback_a = int(float(conf["fallback_a"]))
        has_fallback = before.get("fallback_limit_a") is not None
        note(f"Firmware {before.get('firmware') or 'unbekannt'}, Rückfallgrenze "
             + (f"{before['fallback_limit_a']} A" if has_fallback else "von dieser Firmware nicht unterstützt"))
        try:
            await wb.set_comm_timeout(timeout)
            if has_fallback:
                await wb.set_fallback_limit(fallback_a)
            await self._verify_setup(wb, timeout, fallback_a if has_fallback else None, note)
        except Exception:
            # an earlier result may come from a silence that never reached the timeout
            self._report_fallback(False, None)
            raise
        # path 1: the app disappears while the car charges. Does the timeout pause it?
        during1, after1 = await self._silent_probe(wb, probe, timeout, note)
        limit1 = float(after1["current_limit_a"])
        stopped = bool(during1.get("charging")) and not after1.get("charging")
        timeout_safe = limit1 >= 6.0 and not stopped
        line1 = f"Aus dem Laden: nach dem Timeout {de(limit1)} A, {after1['state_text']} " + (
            "(lädt weiter)" if timeout_safe else "(pausiert, deshalb setzt die App den längsten Timeout)")
        if not timeout_safe:
            note("Zweiter Schritt entfällt: schon der Timeout aus dem Laden pausiert")
            passed, line2 = False, "Aus der Pause: nicht geprüft"
        else:
            # path 2: the app disappears while the car is paused. Does it charge again?
            _, after2 = await self._silent_probe(wb, 0.0, timeout, note)
            limit2 = float(after2["current_limit_a"])
            passed = limit2 >= 6.0
            if passed and during1.get("charging"):
                # the car wanted energy: the limit alone is not enough, it has to charge again
                for _ in range(6):
                    if after2.get("charging"):
                        break
                    await asyncio.sleep(5)
                    after2 = await wb.poll()
                note(f"Danach: {after2['state_text']}, Leistung {after2['power_w']} W")
                if not after2.get("charging"):
                    passed = False
            line2 = f"Aus der Pause: nach dem Timeout {de(limit2)} A, {after2['state_text']} " + (
                "(lädt wieder)" if passed else "(bleibt pausiert, deshalb pausiert die App nie)")
        test["passed"] = passed
        test["timeout_safe"] = timeout_safe
        hint = "" if passed or has_fallback else " · Diese Firmware kennt keine Rückfallgrenze; ab Firmware 1.8 lädt die Wallbox nach dem Timeout mit dem Rückfallstrom."
        test["result"] = ("Bestanden. " if passed else "Nicht bestanden. ") + " · ".join([line1, line2]) + hint
        self._report_fallback(passed, timeout_safe)

    async def _verify_setup(self, wb: AbbTerraAC, timeout: int, fallback_a: int | None, note) -> None:
        """The charger reports the timeout (4020h) and fallback limit (4024h) just written."""
        v: dict[str, Any] = {}
        for _ in range(3):
            await asyncio.sleep(2)
            v = await wb.poll()
            ok_timeout = v.get("comm_timeout_s") is not None and int(v["comm_timeout_s"]) == timeout
            ok_fallback = fallback_a is None or (v.get("fallback_limit_a") is not None and int(v["fallback_limit_a"]) == fallback_a)
            if ok_timeout and ok_fallback:
                note(f"Timeout {timeout} s übernommen" + (f", Rückfallgrenze {fallback_a} A übernommen (bleibt so: das ist der Rückfallstrom)" if fallback_a is not None else ""))
                return
        if v.get("comm_timeout_s") is None:
            raise RuntimeError("Test ungültig: die Wallbox meldet ihren Timeout nicht (4020h), ob sie die Funkstille bemerkt, ist nicht prüfbar")
        if int(v["comm_timeout_s"]) != timeout:
            raise RuntimeError(f"Test ungültig: die Wallbox übernimmt den Timeout nicht (meldet {v['comm_timeout_s']} s statt {timeout} s), die Funkstille hätte nichts bewirkt")
        raise RuntimeError(f"Test ungültig: die Wallbox übernimmt die Rückfallgrenze nicht (meldet {v.get('fallback_limit_a')} A statt {fallback_a} A)")

    async def _silent_probe(self, wb: AbbTerraAC, amps: float, timeout: int, note) -> tuple[dict[str, Any], dict[str, Any]]:
        """Write `amps`, check that the charger took it, stay silent past the timeout and
        return the charger's values before and after the silence."""
        await wb.set_current_limit(amps)
        expected = amps if amps >= 6 else 0.0
        during: dict[str, Any] = {}
        took = None
        for _ in range(3):
            # the charger reports a new limit after a moment
            await asyncio.sleep(2)
            during = await wb.poll()
            took = during["current_limit_a"]
            if abs(took - expected) <= 1.0:
                break
        if took is None or abs(took - expected) > 1.0:
            raise RuntimeError(f"Wallbox übernimmt {amps:.0f} A nicht (meldet {de(took)} A), Test ungültig")
        silence = timeout + 15
        note(f"{amps:.0f} A gesetzt und übernommen ({during['state_text']}), {silence} s Funkstille")
        self.silence_wallbox_until = time.time() + silence
        wb.close()
        await asyncio.sleep(silence)
        self.silence_wallbox_until = time.time() + 2
        after = await wb.poll()
        note(f"Danach: Grenze {de(after['current_limit_a'])} A, Zustand {after['state']} ({after['state_text']}), Leistung {after['power_w']} W")
        return during, after
