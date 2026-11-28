"""Charging control: on/off and current of the wallbox from the PV surplus.

Failsafe design ("die Säule läuft ohne die App weiter wie bisher"):
- The app never stops a charging session (4105h); it pauses by writing a current limit
  below 6 A, which the charger treats as Pause, and resumes by writing >= 6 A.
- Whenever no car is plugged in, and on every shutdown, the limit goes back to the
  fallback current (default 16 A = what the wallbox did before the app).
- The communication timeout (4106h) is set (and checked against the 4020h readback), and
  the limit is re-written as a heartbeat, so a charger that loses the app notices.
- What the Terra AC does after the timeout is not specified by ABB. Until the fallback test
  in the UI proved on the real charger that it charges again after the timeout from a pause
  (`fallback_verified`), the app never pauses: "Nur PV" charges with the minimum current
  instead, and "Aus" cannot be chosen. A crash then leaves at worst the minimum current.
- Every write needs SONNENWERK_CONTROL and the device's own `allow_writes`.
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
    storage_hold: bool = False
    test: dict[str, Any] | None = None
    mismatch_count: int = 0
    fallback_detected: bool = False
    pause_blocked: bool = False
    storage_error: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)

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
        }


def battery_allowed(soc: float | None, conf: dict[str, Any], holding: bool = False) -> bool:
    """Battery may feed the car; 2 % hysteresis while the hold is active."""
    margin = 2.0 if holding else 0.0
    return bool(conf["battery_for_car"]) and soc is not None and soc > float(conf["battery_min_soc"]) + margin


def surplus_for_car(snap: dict[str, Any], conf: dict[str, Any]) -> float:
    """Power the car may use, W: PV minus the house, minus what the battery should get
    first, plus what the battery may give to the car."""
    house = max(0.0, snap["load_w"] - snap["ev_w"])
    available = snap["pv_w"] - house
    soc = snap.get("soc")
    if soc is not None and soc < conf["battery_priority_soc"]:
        available -= conf["bat_max_charge_w"]
    if battery_allowed(soc, conf):
        available += conf["bat_max_discharge_w"]
    return available


def target_current(snap: dict[str, Any], conf: dict[str, Any], st: ControlState, now: float) -> tuple[float, str, str]:
    """Returns (amps, phase, reason). 0 A = pause."""
    mode = conf["mode"]
    min_a, max_a = float(conf["min_a"]), float(conf["max_a"])
    per_amp = conf["voltage"] * conf["phases"]
    available = surplus_for_car(snap, conf)
    st.available_w = available
    amps = math.floor(available / per_amp) if per_amp else 0
    if mode == "off":
        return 0.0, "paused", "Laden ausgeschaltet"
    if mode == "now":
        return max_a, "charging", "Sofortladen"
    if mode == "minpv":
        st.surplus_since = st.deficit_since = None
        return float(max(min_a, min(max_a, amps))), "charging", (
            f"Mindeststrom + {max(0, amps - min_a):.0f} A PV" if amps > min_a else "Mindeststrom"
        )
    # pv only, with start/stop delays against clouds
    charging = st.phase == "charging"
    if amps >= min_a:
        st.deficit_since = None
        if charging:
            return float(min(max_a, amps)), "charging", f"PV-Überschuss {available:.0f} W"
        if st.surplus_since is None:
            st.surplus_since = now
        waited = now - st.surplus_since
        if waited >= conf["start_delay_s"]:
            return float(min(max_a, amps)), "charging", f"PV-Überschuss {available:.0f} W"
        return 0.0, "waiting", f"Überschuss reicht, Start in {conf['start_delay_s'] - waited:.0f} s"
    st.surplus_since = None
    if charging:
        if st.deficit_since is None:
            st.deficit_since = now
        waited = now - st.deficit_since
        if waited < conf["stop_delay_s"]:
            return min_a, "charging", f"Überschuss zu gering, Pause in {conf['stop_delay_s'] - waited:.0f} s"
    need = min_a * per_amp
    return 0.0, "paused", f"Warte auf PV-Überschuss ({max(0, available):.0f} von {need:.0f} W)"


class ChargeController:
    def __init__(
        self,
        get_conf: Callable[[], dict[str, Any]],
        emit: Callable[..., Awaitable[None]] | None = None,
        db: Database | None = None,
        on_fallback_result: Callable[[bool], None] | None = None,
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
        self.state.storage_hold = self._persisted_hold()

    # --- persistence of the battery hold ------------------------------------------------
    def _persisted_hold(self) -> bool:
        if self.db is None:
            return False
        row = self.db.one("SELECT value FROM meta WHERE key='storage_hold'")
        return bool(row and row["value"] == "1")

    def _persist_hold(self, hold: bool) -> None:
        self.state.storage_hold = hold
        if self.db is not None:
            self.db.execute(
                "INSERT INTO meta (key, value) VALUES ('storage_hold', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("1" if hold else "0",),
            )

    def wallbox_writable(self) -> bool:
        return self.enabled and self.wallbox is not None and self.wallbox.writes_allowed

    def storage_writable(self) -> bool:
        return self.enabled and self.storage is not None and self.storage.writes_allowed

    async def _event(self, level: str, category: str, message: str) -> None:
        if self.emit:
            await self.emit(level, category, message, device="wallbox")

    # --- control loop -------------------------------------------------------------------
    async def tick(self, snap: dict[str, Any], now: float | None = None) -> None:
        now = time.time() if now is None else now
        conf = self.get_conf()
        self.state.mode = conf["mode"]
        try:
            await self._wallbox_tick(snap, conf, now)
        except Exception as exc:
            self.state.phase, self.state.reason = "fallback", f"Schreiben fehlgeschlagen: {exc}"
            self.state.timeout_set = False
            log.warning("Ladesteuerung (Wallbox): %s", exc)
        try:
            await self._storage(snap, conf)
            self.state.storage_error = None
        except Exception as exc:
            self.state.storage_error = str(exc)
            log.warning("Ladesteuerung (Speicher): %s", exc)

    async def _wallbox_tick(self, snap: dict[str, Any], conf: dict[str, Any], now: float) -> None:
        st = self.state
        wb_values = snap.get("wallbox")
        if not self.wallbox_writable():
            st.phase = "disabled"
            if not self.enabled:
                st.reason = "Steuerung deaktiviert (nur Anzeige)"
            elif self.wallbox is None:
                st.reason = "Keine Wallbox konfiguriert"
            else:
                st.reason = "Schreibzugriff auf die Wallbox nicht freigegeben"
            return
        if st.test is not None or now < self.silence_wallbox_until:
            st.phase = "test"
            return
        if not wb_values:
            st.phase, st.reason = "fallback", "Wallbox nicht erreichbar"
            st.timeout_set = False
            return
        readback = wb_values.get("comm_timeout_s")
        if not st.timeout_set or (readback is not None and int(readback) != int(conf["comm_timeout_s"])):
            await self.wallbox.set_comm_timeout(conf["comm_timeout_s"])
            st.timeout_set = True
        st.pause_blocked = False
        if not wb_values.get("plugged"):
            target, phase, reason = float(conf["fallback_a"]), "idle", "Kein Fahrzeug, Rückfallstrom gesetzt"
            st.surplus_since = st.deficit_since = None
        else:
            target, phase, reason = target_current(snap, conf, st, now)
            if target < float(conf["min_a"]) and not conf.get("fallback_verified"):
                # without a proven fallback a pause could outlive a crash of the app
                target, phase = float(conf["min_a"]), "charging"
                reason = f"{reason}. Pause gesperrt, bis der Rückfalltest bestanden ist: lädt mit Mindeststrom"
                st.pause_blocked = True
        await self._check_readback(wb_values)
        if target != st.written_a or now - st.last_write >= conf["heartbeat_s"]:
            await self.wallbox.set_current_limit(target)
            st.written_a, st.last_write = target, now
        st.target_a, st.phase, st.reason = target, phase, reason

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

    async def _storage(self, snap: dict[str, Any], conf: dict[str, Any]) -> None:
        """Keeps the battery from discharging into the car when that is not allowed (or the
        SoC limit is reached), via the SMA external setpoint 0 W. Runs independently of the
        wallbox: without wallbox data, control or permission, a hold is released."""
        st = self.state
        if self.storage is None:
            return  # a hold on a removed storage was released before the rebuild
        active = bool(conf.get("storage_control")) and self.storage_writable() and self.wallbox is not None
        wb = snap.get("wallbox")
        hold = False
        if active and wb and snap.get("storage") is not None:
            soc = snap.get("soc")
            car = snap["ev_w"] > 100
            would_discharge = snap["load_w"] > snap["pv_w"] + 50
            hold = car and would_discharge and not battery_allowed(soc, conf, st.storage_hold)
        if hold and not st.storage_hold:
            await self.storage.conn.write(SMA_REG_SETPOINT, [0, 0])
            await self.storage.conn.write(SMA_REG_CTRL, [0, 802])
            self._persist_hold(True)
        elif not hold and st.storage_hold:
            await self._release_storage()

    async def _release_storage(self) -> None:
        """Back to the storage's own control; the hold flag stays until the write worked."""
        assert self.storage is not None
        await self.storage.conn.write(SMA_REG_CTRL, [0, 803])
        self._persist_hold(False)

    async def restore(self) -> None:
        """Back to "wie bisher": fallback current, battery released. Called on shutdown and
        before the devices are rebuilt."""
        conf = self.get_conf()
        if self.wallbox_writable():
            try:
                await self.wallbox.set_current_limit(conf["fallback_a"])
                self.state.written_a = conf["fallback_a"]
            except Exception as exc:
                log.warning("Rückstellung der Wallbox fehlgeschlagen: %s", exc)
        if self.storage is not None and self.state.storage_hold:
            try:
                await self._release_storage()
            except Exception as exc:
                log.warning("Freigabe des Speichers fehlgeschlagen (wird wiederholt): %s", exc)

    # --- Option B: short tests on the real charger, previous state restored ---------------
    def start_test(self, kind: str, amps: float | None, duration: int) -> dict[str, Any]:
        if not self.enabled:
            raise RuntimeError("Steuerung deaktiviert (SONNENWERK_CONTROL=false): keine Schreibtests")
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
            note(f"Vorher: Grenze {before['current_limit_a']:.1f} A, Zustand {before['state']}, Timeout {before['comm_timeout_s']} s")
            if kind == "current":
                await wb.set_current_limit(amps or 0)
                note(f"Stromgrenze {amps:.1f} A geschrieben")
                end = time.time() + duration
                while time.time() < end:
                    await asyncio.sleep(5)
                    v = await wb.poll()
                    note(f"Grenze {v['current_limit_a']:.1f} A, Leistung {v['power_w']} W, Zustand {v['state']}")
                test["result"] = "ok"
            elif kind == "fallback":
                # the case that matters: the app paused the car and then disappears
                timeout = max(10, min(int(self.get_conf()["comm_timeout_s"]), 60))
                await wb.set_comm_timeout(timeout)
                await wb.set_current_limit(0)
                note(f"Timeout {timeout} s und Pause (0 A) gesetzt, Funkstille beginnt")
                silence = timeout + 15
                self.silence_wallbox_until = time.time() + silence
                wb.close()
                await asyncio.sleep(silence)
                self.silence_wallbox_until = 0.0
                v = await wb.poll()
                note(f"Nach {silence} s ohne Kommunikation: Grenze {v['current_limit_a']:.1f} A, Zustand {v['state']} ({v['state_text']})")
                passed = v["current_limit_a"] >= 6.0
                test["passed"] = passed
                if passed:
                    test["result"] = f"Bestanden: Wallbox lädt nach dem Timeout wieder mit {v['current_limit_a']:.1f} A"
                else:
                    test["result"] = "Nicht bestanden: Wallbox bleibt nach dem Timeout pausiert. Die App pausiert deshalb nie, sondern lädt mit Mindeststrom"
                if self.on_fallback_result:
                    self.on_fallback_result(passed)
            else:
                raise ValueError(kind)
        except Exception as exc:
            note(f"Fehler: {exc}")
            test["result"] = f"Fehler: {exc}"
        finally:
            self.silence_wallbox_until = 0.0
            conf = self.get_conf()
            restore_a = previous_target if previous_target is not None else float(conf["fallback_a"])
            restore_timeout = before["comm_timeout_s"] if before and before.get("comm_timeout_s") else conf["comm_timeout_s"]
            try:
                await wb.set_current_limit(restore_a)
                await wb.set_comm_timeout(restore_timeout)
                note(f"Zurückgestellt auf {restore_a:.1f} A, Timeout {restore_timeout} s")
            except Exception as exc:
                note(f"Rückstellung fehlgeschlagen: {exc}")
            test["finished"] = time.time()
            self.state.history = ([dict(test)] + self.state.history)[:10]
            self.state.test = None
            self.state.written_a = None  # force a fresh write on the next tick
            self.state.timeout_set = False
