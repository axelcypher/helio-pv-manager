"""Writes simulated history (five-minute rows, days, sessions) into an empty database, so the
charts have something to show before real data exists. Rows are tagged source='sim'."""

from __future__ import annotations

from datetime import datetime

import logging
import math
import time
from zoneinfo import ZoneInfo

from ..db import Database
from ..energy import refresh_day, split_ev, write_inputs, write_sample
from ..timeutil import BUCKET, local_day
from .model import ARRAYS, Site, input_share

log = logging.getLogger(__name__)


def seed(db: Database, days: int, zone: ZoneInfo, end: float | None = None, step: int = 60) -> int:
    end = int((end or time.time()) // BUCKET * BUCKET)
    start = end - days * 86400
    site = Site()
    site.battery.soc = 30.0
    rows = 0
    touched: set[str] = set()
    session = None
    with db.tx():
        for b in range(start, end, BUCKET):
            acc = {k: 0.0 for k in (*ARRAYS, "house", "ev", "charge", "discharge", "import", "export")}
            soc = None
            peak = 0.0
            for t in range(b, b + BUCKET, step):
                # a simple PV-surplus controller for the car (as the app would do)
                now = site.now or site.step(t, 1.0)
                surplus = now.get("pv", 0) - now.get("house", 0) - (1500 if now.get("soc", 0) < 80 else 0)
                amps = math.floor(surplus / 690)
                # "Nur Sonnenstrom" in the sunny months, "Sonne + etwas Netz" in winter, with
                # the battery kept out of the car, as the app does
                winter = datetime.fromtimestamp(t, zone).month in (11, 12, 1, 2)
                if not site.car.plugged:
                    site.wallbox.limit_a = 0
                elif winter:
                    site.wallbox.limit_a = max(6, min(16, amps))
                else:
                    site.wallbox.limit_a = min(16, amps) if amps >= 6 else 0
                # the app holds the battery only while the car actually draws power
                site.battery.hold = site.car.plugged and site.car.need_wh > 0 and site.wallbox.limit_a >= 6
                now = site.step(t, step)
                for k in acc:
                    acc[k] += now[k] * step / 3600
                soc = now["soc"]
                peak = max(peak, now["pv"])
            n = BUCKET / 3600
            pv_wh = sum(acc[a] for a in ARRAYS)
            load_wh = acc["house"] + acc["ev"]
            ev_pv, ev_bat = split_ev(pv_wh, load_wh, acc["ev"], acc["discharge"])
            row = {
                "ts": b,
                "pv_w": round(pv_wh / n, 1),
                "load_w": round(load_wh / n, 1),
                "import_w": round(acc["import"] / n, 1),
                "export_w": round(acc["export"] / n, 1),
                "bat_charge_w": round(acc["charge"] / n, 1),
                "bat_discharge_w": round(acc["discharge"] / n, 1),
                "ev_w": round(acc["ev"] / n, 1),
                "soc": round(soc, 1) if soc is not None else None,
                "pv_wh": round(pv_wh, 2),
                "load_wh": round(load_wh, 2),
                "import_wh": round(acc["import"], 2),
                "export_wh": round(acc["export"], 2),
                "bat_charge_wh": round(acc["charge"], 2),
                "bat_discharge_wh": round(acc["discharge"], 2),
                "ev_wh": round(acc["ev"], 2),
                "ev_pv_wh": round(ev_pv, 2),
                "ev_bat_wh": round(ev_bat, 2),
                "source": "sim",
            }
            write_sample(db, row, {a: (round(acc[a], 2), round(acc[a] / n, 1)) for a in ARRAYS})
            inputs = {}
            for a in ARRAYS:
                share = input_share(a, b + BUCKET / 2)
                for letter, part in (("A", share), ("B", 1 - share)):
                    inputs[f"{a}:{letter}"] = (round(acc[a] * part, 2), round(acc[a] * part / n, 1))
            write_inputs(db, b, inputs, "sim")
            touched.add(local_day(b, zone))
            rows += 1
            # sessions
            if site.car.plugged and session is None:
                mode = "minpv" if datetime.fromtimestamp(b, zone).month in (11, 12, 1, 2) else "pv"
                session = {"start_ts": b, "energy_wh": 0.0, "pv_wh": 0.0, "bat_wh": 0.0, "max_power_w": 0.0, "mode": mode}
            if session is not None:
                session["energy_wh"] += acc["ev"]
                session["pv_wh"] += ev_pv
                session["bat_wh"] += ev_bat
                session["max_power_w"] = max(session["max_power_w"], acc["ev"] / n)
                if not site.car.plugged:
                    grid = session["energy_wh"] - session["pv_wh"] - session["bat_wh"]
                    cost = grid / 1000 * 0.33 + (session["pv_wh"] + session["bat_wh"]) / 1000 * 0.0794
                    db.execute(
                        "INSERT INTO ev_sessions (start_ts, end_ts, energy_wh, pv_wh, bat_wh, max_power_w, mode, cost_eur, source) VALUES (?,?,?,?,?,?,?,?, 'sim')",
                        (session["start_ts"], b, round(session["energy_wh"], 1), round(session["pv_wh"], 1), round(session["bat_wh"], 1), round(session["max_power_w"]), session["mode"], round(cost, 2)),
                    )
                    session = None
        for day in sorted(touched):
            refresh_day(db, day, zone)
        db.execute(
            "INSERT INTO events (ts, level, category, device, message, source) VALUES (?, 'info', 'system', NULL, ?, 'sim')",
            (end, f"Simulierte Historie für {days} Tage angelegt"),
        )
    log.info("Simulierte Historie: %d Fünf-Minuten-Werte über %d Tage", rows, days)
    return rows
