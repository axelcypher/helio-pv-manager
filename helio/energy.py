"""Energy bookkeeping: power snapshots -> five-minute rows -> daily rows."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .db import ENERGY_FIELDS, Database
from .gaps import ESTIMATE, GapWatcher
from .timeutil import BUCKET, day_bounds, local_day

log = logging.getLogger("helio.energy")


def split_ev(pv_wh: float, load_wh: float, ev_wh: float, bat_discharge_wh: float) -> tuple[float, float]:
    """Share of the car's energy that came from PV and from the battery (rest: grid).
    The house is served first, the car gets what is left."""
    house_wh = max(0.0, load_wh - ev_wh)
    ev_pv = max(0.0, min(ev_wh, pv_wh - house_wh))
    ev_bat = max(0.0, min(ev_wh - ev_pv, bat_discharge_wh))
    return ev_pv, ev_bat


COUNTER_MAP = {
    # energy field: (counter key in snapshot, max plausible W)
    "import_wh": ("grid_import_total_wh", 60000),
    "export_wh": ("grid_export_total_wh", 30000),
    "bat_charge_wh": ("bat_charge_total_wh", 10000),
    "bat_discharge_wh": ("bat_discharge_total_wh", 10000),
}


@dataclass
class Bucket:
    start: int
    last_ts: float | None = None
    last_power: dict[str, float] = field(default_factory=dict)
    integrated: dict[str, float] = field(default_factory=dict)
    inv_integrated: dict[str, float] = field(default_factory=dict)
    # per PV input (MPPT), key "<device>:A" / "<device>:B"
    inp_integrated: dict[str, float] = field(default_factory=dict)
    load_from_ac: bool = False
    power_sum: dict[str, float] = field(default_factory=dict)
    soc_last: float | None = None
    samples: int = 0
    counters_start: dict[str, float | None] = field(default_factory=dict)
    counters_end: dict[str, float | None] = field(default_factory=dict)
    peak_pv: float = 0.0
    has_data: bool = False


class Accumulator:
    def __init__(self, db: Database, zone: ZoneInfo, source: str = "live", battery_wh: Callable[[], float | None] | None = None):
        self.db = db
        self.zone = zone
        self.source = source
        # gaps are filled from the device counters for real devices only (the simulator's
        # rows are thrown away as a whole, estimates would stay behind)
        self.gaps = GapWatcher(db, zone, source, battery_wh or (lambda: None)) if source == "live" else None
        self.bucket: Bucket | None = None
        self.prev_counters: dict[str, float | None] = {}
        # the first bucket after a start may continue a bucket flushed by the previous run
        # (restart inside a five-minute window): its energy is added, not replaced
        self._first = True

    def add(self, ts: float, snap: dict[str, Any]) -> dict[str, Any] | None:
        """Feed one snapshot; returns the closed five-minute row when a bucket ends."""
        start = int(ts // BUCKET * BUCKET)
        if self.gaps is not None:
            try:
                if self.gaps.observe(ts, dict(snap.get("counters", {})), snap.get("soc")):
                    # counters from before the gap belong to the gap, not to the next row
                    self.prev_counters = {}
                elif self.gaps.resume:
                    # restart without a whole missing interval: continue from the last row
                    # (not with a hybrid: its consumption is integrated and would miss the
                    # minutes the counters add)
                    if not snap.get("load_from_ac"):
                        self.prev_counters = dict(self.gaps.resume)
                    self.gaps.resume = {}
            except Exception:  # noqa: BLE001 - estimating gaps must never stop the recording
                log.exception("Lückenerkennung fehlgeschlagen")
                self.gaps.pending = None
        closed = None
        if self.bucket is not None and start != self.bucket.start:
            closed = self._close(self.bucket)
        if self.bucket is None or start != self.bucket.start:
            prev = self.bucket
            self.bucket = Bucket(start=start, counters_start=dict(self.prev_counters))
            if prev is not None and prev.last_ts is not None and ts - prev.last_ts <= 30:
                # the interval across the boundary belongs to the new bucket
                self.bucket.last_ts = prev.last_ts
                self.bucket.last_power = dict(prev.last_power)
        b = self.bucket
        powers = {
            "pv_w": snap["pv_w"],
            "load_w": snap["load_w"],
            "import_w": snap["import_w"],
            "export_w": snap["export_w"],
            "bat_charge_w": snap["bat_charge_w"],
            "bat_discharge_w": snap["bat_discharge_w"],
            "ev_w": snap["ev_w"],
        }
        if snap.get("load_from_ac"):
            b.load_from_ac = True
        inv = {k: v.get("power_w", 0.0) for k, v in snap.get("inverters", {}).items()}
        inp = pv_inputs(snap)
        if b.last_ts is not None:
            dt = min(ts - b.last_ts, 30.0)
            for key, p in powers.items():
                prev = b.last_power.get(key, p)
                b.integrated[key] = b.integrated.get(key, 0.0) + (prev + p) / 2 * dt / 3600
            for key, p in inv.items():
                prev = b.last_power.get("inv:" + key, p)
                b.inv_integrated[key] = b.inv_integrated.get(key, 0.0) + (prev + p) / 2 * dt / 3600
            for key, p in inp.items():
                prev = b.last_power.get("inp:" + key, p)
                b.inp_integrated[key] = b.inp_integrated.get(key, 0.0) + (prev + p) / 2 * dt / 3600
        b.last_ts = ts
        b.last_power = dict(powers) | {"inv:" + k: v for k, v in inv.items()} | {"inp:" + k: v for k, v in inp.items()}
        for key, p in powers.items():
            b.power_sum[key] = b.power_sum.get(key, 0.0) + p
        b.samples += 1
        b.has_data = True
        if snap.get("soc") is not None:
            b.soc_last = snap["soc"]
        b.peak_pv = max(b.peak_pv, snap["pv_w"])
        counters = dict(snap.get("counters", {}))
        b.counters_end = counters
        if not b.counters_start:
            b.counters_start = counters
        self.prev_counters = counters
        return closed

    def _close(self, b: Bucket) -> dict[str, Any]:
        n = max(1, b.samples)
        row: dict[str, Any] = {"ts": b.start, "source": self.source}
        for key, total in b.power_sum.items():
            row[key] = round(total / n, 1)
        row["soc"] = b.soc_last
        energies = {
            "pv_wh": b.integrated.get("pv_w", 0.0),
            "import_wh": b.integrated.get("import_w", 0.0),
            "export_wh": b.integrated.get("export_w", 0.0),
            "bat_charge_wh": b.integrated.get("bat_charge_w", 0.0),
            "bat_discharge_wh": b.integrated.get("bat_discharge_w", 0.0),
            "ev_wh": b.integrated.get("ev_w", 0.0),
        }
        # device counters are more exact than integrating samples, when both ends are known
        for fld, (key, max_w) in COUNTER_MAP.items():
            delta = _delta(b.counters_start.get(key), b.counters_end.get(key), max_w)
            if delta is not None:
                energies[fld] = delta
        inv_energy: dict[str, float] = {}
        for dev, integrated in b.inv_integrated.items():
            delta = _delta(b.counters_start.get("inv_total:" + dev), b.counters_end.get("inv_total:" + dev), 12000)
            inv_energy[dev] = delta if delta is not None else integrated
        if inv_energy:
            energies["pv_wh"] = sum(inv_energy.values())
        if b.load_from_ac:
            # with a hybrid the AC side is the exact balance (no conversion losses inside)
            energies["load_wh"] = b.integrated.get("load_w", 0.0)
        else:
            energies["load_wh"] = max(
                0.0,
                energies["pv_wh"] + energies["import_wh"] + energies["bat_discharge_wh"]
                - energies["export_wh"] - energies["bat_charge_wh"],
            )
        energies["ev_wh"] = min(energies["ev_wh"], energies["load_wh"])
        energies["ev_pv_wh"], energies["ev_bat_wh"] = split_ev(
            energies["pv_wh"], energies["load_wh"], energies["ev_wh"], energies["bat_discharge_wh"]
        )
        inp_energy = dict(b.inp_integrated)
        if self._first:
            self._first = False
            for key in inp_energy:
                old = self.db.one("SELECT energy_wh FROM input_samples WHERE ts=? AND input=? AND source=?", (b.start, key, self.source))
                if old and old["energy_wh"]:
                    inp_energy[key] += old["energy_wh"]
            prev = self.db.one("SELECT * FROM samples WHERE ts=? AND source=?", (b.start, self.source))
            if prev:
                for k in list(energies):
                    energies[k] += prev.get(k) or 0.0
                for dev in inv_energy:
                    old = self.db.one("SELECT energy_wh FROM inverter_samples WHERE ts=? AND device=?", (b.start, dev))
                    if old and old["energy_wh"]:
                        inv_energy[dev] += old["energy_wh"]
        row.update({k: round(v, 2) for k, v in energies.items()})
        write_sample(self.db, row, {k: (round(v, 2), b.last_power.get("inv:" + k)) for k, v in inv_energy.items()})
        write_inputs(self.db, b.start, {k: (round(v, 2), b.last_power.get("inp:" + k)) for k, v in inp_energy.items()}, self.source)
        refresh_day(self.db, local_day(b.start, self.zone), self.zone, peak_pv=b.peak_pv)
        if self.gaps is not None and b.last_ts is not None:
            try:
                self.gaps.persist(b.last_ts, b.counters_end, b.soc_last)
            except Exception:  # noqa: BLE001
                log.exception("Zählerstände nicht gespeichert")
        return row

    def flush(self) -> dict[str, Any] | None:
        if self.bucket is None or self.bucket.samples < 2:
            return None
        row = self._close(self.bucket)
        self.bucket = None
        return row


def pv_inputs(snap: dict[str, Any]) -> dict[str, float]:
    """DC power per PV input of every inverter in a snapshot (offline inputs are left out)."""
    out: dict[str, float] = {}
    for dev, inv in (snap.get("inverters") or {}).items():
        values = inv.get("values") or {}
        if not inv.get("online", True):
            continue
        for letter in ("a", "b"):
            p = values.get(f"dc_power_{letter}_w")
            if p is not None:
                out[f"{dev}:{letter.upper()}"] = max(0.0, float(p))
    return out


def write_inputs(db: Database, ts: int, inputs: dict[str, tuple[float, float | None]], source: str = "live") -> None:
    for key, (energy, power) in inputs.items():
        db.execute(
            "INSERT INTO input_samples (ts, input, power_w, energy_wh, source) VALUES (?,?,?,?,?) "
            "ON CONFLICT(ts, input) DO UPDATE SET power_w=excluded.power_w, energy_wh=excluded.energy_wh, source=excluded.source",
            (ts, key, power, energy, source),
        )


def _delta(start: float | None, end: float | None, max_w: float) -> float | None:
    if start is None or end is None:
        return None
    d = end - start
    if d < 0 or d > max_w * BUCKET / 3600 * 1.5:
        return None
    return float(d)


def write_sample(db: Database, row: dict[str, Any], inverters: dict[str, tuple[float, float | None]] | None = None) -> None:
    cols = list(row.keys())
    db.execute(
        f"INSERT INTO samples ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
        f"ON CONFLICT(ts) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in cols if c != 'ts')}",
        [row[c] for c in cols],
    )
    for dev, (energy, power) in (inverters or {}).items():
        db.execute(
            "INSERT INTO inverter_samples (ts, device, power_w, energy_wh, source) VALUES (?,?,?,?,?) "
            "ON CONFLICT(ts, device) DO UPDATE SET power_w=excluded.power_w, energy_wh=excluded.energy_wh, source=excluded.source",
            (row["ts"], dev, power, energy, row.get("source", "live")),
        )


def day_source(sources: set[str]) -> str:
    """Label of a day from the sources of its five-minute rows: one source as is, measured
    plus estimated rows "partly_estimated", anything with imported rows "mixed"."""
    if len(sources) == 1:
        return next(iter(sources))
    if ESTIMATE in sources and not sources & {"import", "import_month"}:
        return "partly_estimated"
    return "mixed"


def refresh_day(db: Database, day: str, zone: ZoneInfo, peak_pv: float | None = None) -> None:
    """Recompute a daily row from its five-minute rows. Days that only exist as imported
    daily values (no five-minute rows) are left alone; an imported daily value is kept until
    the five-minute rows cover (nearly) the whole day, e.g. on the day of commissioning."""
    start, end = day_bounds(day, zone)
    sums = db.one(
        f"SELECT COUNT(*) AS n, {', '.join(f'COALESCE(SUM({f}),0) AS {f}' for f in ENERGY_FIELDS)}, "
        "MAX(CASE WHEN source != 'estimate' THEN pv_w END) AS pv_peak_w, MIN(soc) AS soc_min, MAX(soc) AS soc_max, "
        "GROUP_CONCAT(DISTINCT source) AS sources FROM samples WHERE ts >= ? AND ts < ?",
        (start, end),
    )
    if not sums or not sums["n"]:
        return
    sources = set((sums["sources"] or "live").split(","))
    source = day_source(sources)
    current = db.one("SELECT source FROM daily WHERE day=?", (day,))
    if current and current["source"] in ("import", "import_month") and source != "import":
        # an imported daily value stays until measured rows cover (nearly) the whole day;
        # estimated rows never replace it
        if sums["n"] < 0.95 * (end - start) / BUCKET or ESTIMATE in sources:
            return
    peak = max(filter(None, (sums["pv_peak_w"], peak_pv)), default=None)
    existing = db.one("SELECT pv_peak_w FROM daily WHERE day=?", (day,))
    if existing and existing["pv_peak_w"] and peak is not None:
        peak = max(peak, existing["pv_peak_w"])
    cols = list(ENERGY_FIELDS) + ["pv_peak_w", "soc_min", "soc_max", "source"]
    values = [sums[f] for f in ENERGY_FIELDS] + [peak, sums["soc_min"], sums["soc_max"], source]
    db.execute(
        f"INSERT INTO daily (day, {', '.join(cols)}) VALUES (?, {', '.join('?' for _ in cols)}) "
        f"ON CONFLICT(day) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in cols)}",
        [day] + values,
    )
    # per-device rows left from estimated samples that an import replaced
    db.execute(
        "DELETE FROM inverter_daily WHERE day=? AND source IN (?, 'partly_estimated') AND device NOT IN "
        "(SELECT DISTINCT device FROM inverter_samples WHERE ts >= ? AND ts < ?)",
        (day, ESTIMATE, start, end),
    )
    db.execute(
        "DELETE FROM input_daily WHERE day=? AND source IN (?, 'partly_estimated') AND input NOT IN "
        "(SELECT DISTINCT input FROM input_samples WHERE ts >= ? AND ts < ?)",
        (day, ESTIMATE, start, end),
    )
    for inv in db.query(
        "SELECT device, SUM(energy_wh) AS e, MAX(power_w) AS p, GROUP_CONCAT(DISTINCT source) AS s FROM inverter_samples "
        "WHERE ts >= ? AND ts < ? GROUP BY device",
        (start, end),
    ):
        db.execute(
            "INSERT INTO inverter_daily (day, device, energy_wh, peak_w, source) VALUES (?,?,?,?,?) "
            "ON CONFLICT(day, device) DO UPDATE SET energy_wh=excluded.energy_wh, peak_w=excluded.peak_w, source=excluded.source",
            (day, inv["device"], inv["e"], inv["p"], day_source(set((inv["s"] or "live").split(",")))),
        )
    for inp in db.query(
        "SELECT input, SUM(energy_wh) AS e, MAX(power_w) AS p, GROUP_CONCAT(DISTINCT source) AS s FROM input_samples "
        "WHERE ts >= ? AND ts < ? GROUP BY input",
        (start, end),
    ):
        db.execute(
            "INSERT INTO input_daily (day, input, energy_wh, peak_w, source) VALUES (?,?,?,?,?) "
            "ON CONFLICT(day, input) DO UPDATE SET energy_wh=excluded.energy_wh, peak_w=excluded.peak_w, source=excluded.source",
            (day, inp["input"], inp["e"], inp["p"], day_source(set((inp["s"] or "live").split(",")))),
        )
