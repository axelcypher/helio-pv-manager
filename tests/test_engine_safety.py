"""The engine around the charging control: one dead source, a broken database, shutdown, lost
leadership and a swapped wallbox; what is reported, what a charging session holds, and what the
clean-up of old rows may delete."""

import asyncio
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import helio.engine as engine_module
from helio.config import Config
from helio.controller import device_identity
from helio.db import Database
from helio.devices import make_driver
from helio.energy import refresh_day, write_sample
from helio.engine import Engine
from helio.modbus import ModbusError
from helio.settings import Settings

BERLIN = ZoneInfo("Europe/Berlin")
NOON = datetime(2026, 6, 15, 12, tzinfo=BERLIN).timestamp()
LIMIT, TIMEOUT, HOLD = 0x4100, 0x4106, 40151

DEVICES = [
    {"id": "roof", "name": "Dach", "kind": "sma_inverter", "host": "192.0.2.11", "port": 502, "unit": 3, "enabled": True},
    {"id": "battery", "name": "Batterie", "kind": "sma_storage", "host": "192.0.2.12", "port": 502, "unit": 3, "enabled": True, "allow_writes": True},
    {"id": "wallbox", "name": "Wallbox", "kind": "abb_terra_ac", "host": "192.0.2.13", "port": 502, "unit": 1, "enabled": True, "allow_writes": True},
]
READINGS = {
    "roof": {"power_w": 9000, "total_wh": 5_000_000, "day_wh": 9000, "status": "Ok"},
    "battery": {
        "soc": 95, "charge_w": 0, "discharge_w": 0, "charge_total_wh": 100_000, "discharge_total_wh": 90_000,
        "grid_import_w": 0, "grid_export_w": 1100, "grid_import_total_wh": 1_000_000, "grid_export_total_wh": 2_000_000, "status": "Ok",
    },
    "wallbox": {
        "plugged": True, "charging": True, "current_limit_a": 10.0, "comm_timeout_s": 120, "fallback_limit_a": None, "power_w": 6900,
        "session_wh": 1000, "state": "C2", "error_code": 0,
    },
}


class Wire:
    """In place of the Modbus connection: what the device answers (None = dead) and what was written."""

    def __init__(self, reading):
        self.reading, self.writes, self.polls = dict(reading), [], 0

    async def poll(self):
        self.polls += 1
        if self.reading is None:
            raise ModbusError("keine Verbindung")
        return dict(self.reading)

    async def write(self, register, words):
        if self.reading is None:
            raise ModbusError("keine Verbindung")
        self.writes.append((register, int.from_bytes(b"".join(w.to_bytes(2, "big") for w in words), "big")))

    def close(self):
        pass


@pytest.fixture
def plant(tmp_path, monkeypatch):
    """plant(control=…, **charging settings) -> engine; engine.wires[host] per device."""
    wires = {}

    def wired(conf):
        dev = make_driver(conf)
        wire = wires.setdefault(conf["host"], Wire(READINGS.get(conf["id"], {})))
        dev.conn, dev.poll = wire, wire.poll
        return dev

    monkeypatch.setattr(engine_module, "make_driver", wired)

    def make(control=True, devices=DEVICES, **charging):
        cfg = Config(data_dir=str(tmp_path), simulation=False, fetch_prices=False, fetch_weather=False, timezone="Europe/Berlin", control_enabled=control)
        db = Database(":memory:")
        eng = Engine(cfg, db, Settings(db, cfg))
        eng.settings.set("devices", devices)
        wallbox = next((d for d in devices if d["kind"] == "abb_terra_ac"), None)
        eng.settings.set("charging", {
            "mode": "pv", "fallback_a": 16, "fallback_verified": True, "timeout_safe": True, "fallback_device": device_identity(wallbox) or "", **charging})
        eng.wires = {d["id"]: wires.setdefault(d["host"], Wire(READINGS.get(d["id"], {}))) for d in devices}
        eng.wires_by_host = wires
        return eng

    return make


# --- one source fails -------------------------------------------------------------------------
@pytest.mark.parametrize("dead, expected", [
    ("roof", {"pv_w": 0, "soc": 95, "ev_w": 6900, "grid_known": True, "battery_known": True}),
    ("battery", {"pv_w": 9000, "soc": None, "ev_w": 6900, "grid_known": False, "battery_known": False, "load_estimated": True, "export_w": 0}),
    ("wallbox", {"pv_w": 9000, "soc": 95, "ev_w": 0, "grid_known": True, "wallbox": None}),
])
def test_a_dead_device_is_unknown_and_not_frozen_at_its_last_values(plant, dead, expected):
    async def main():
        eng = plant()
        snap = await eng.poll_once(NOON)
        assert (snap["pv_w"], snap["soc"], snap["ev_w"], snap["export_w"], snap["load_w"], snap["house_w"]) == (9000, 95, 6900, 1100, 7900, 1000)
        eng.wires[dead].reading = None
        snap = await eng.poll_once(NOON + 5)
        assert {k: snap[k] for k in expected} == expected
        # its counters neither: a frozen counter would book the pause as zero energy
        gone = {"roof": {"inv_total:roof"}, "battery": {"grid_import_total_wh", "bat_charge_total_wh"}, "wallbox": set()}[dead]
        assert not gone & set(snap["counters"])
        assert [d["online"] for d in snap["devices"]] == [d["id"] != dead for d in DEVICES]

    asyncio.run(main())


def test_without_the_sun_the_car_stops_although_the_last_reading_was_sunny(plant):
    async def main():
        eng = plant()
        eng.wires["wallbox"].reading["current_limit_a"] = 0.0
        for t in (0, 125):
            await eng.poll_once(NOON + t)
        assert eng.wires["wallbox"].writes[-1] == (LIMIT, 11000)  # 9000 W - 1000 W house = 11 A
        eng.wires["roof"].reading = None
        for t in range(130, 500, 5):
            await eng.poll_once(NOON + t)
        assert eng.wires["wallbox"].writes[-1] == (LIMIT, 0)

    asyncio.run(main())


def test_without_grid_values_no_charge_starts_from_pv(plant):
    """What the house takes is unknown then: the whole generation could already be used."""
    async def main():
        eng = plant()
        eng.wires["battery"].reading = None
        eng.wires["wallbox"].reading.update(power_w=0, charging=False, current_limit_a=0.0)
        for t in range(0, 1200, 30):
            await eng.poll_once(NOON + t)
        assert {value for register, value in eng.wires["wallbox"].writes if register == LIMIT} == {0}

    asyncio.run(main())


@pytest.mark.parametrize("roof, imported, exported, charge, discharge, ev, load, house, grid, battery", [
    (5000, 0, 1000, 0, 0, 0, 4000, 4000, -1000, 0),
    (0, 3000, 0, 0, 500, 0, 3500, 3500, 3000, 500),
    (6000, 0, 500, 2500, 0, 0, 3000, 3000, -500, -2500),
    (0, 5000, 0, 0, 0, 4140, 5000, 860, 5000, 0),
    (0, 4000, 0, 0, 0, 4140, 4000, 0, 4000, 0),  # never a negative house
    (0, 0, 200, 0, 0, 0, 0, 0, -200, 0),  # nor a negative consumption
])
def test_power_balance_and_signs(plant, roof, imported, exported, charge, discharge, ev, load, house, grid, battery):
    """Import and discharge count positive, export and charge negative."""
    async def main():
        eng = plant()
        eng.wires["roof"].reading["power_w"] = roof
        eng.wires["battery"].reading.update(grid_import_w=imported, grid_export_w=exported, charge_w=charge, discharge_w=discharge)
        eng.wires["wallbox"].reading["power_w"] = ev
        snap = await eng.poll_once(NOON)
        assert (snap["load_w"], snap["house_w"], snap["grid_w"], snap["battery_w"]) == (load, house, grid, battery)

    asyncio.run(main())


# --- the control goes on ------------------------------------------------------------------------
def test_a_broken_database_does_not_stop_the_control(plant, monkeypatch):
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    async def main():
        eng = plant(mode="now")
        await eng.poll_once(NOON)
        for name in ("execute", "query", "one", "insert", "tx"):
            monkeypatch.setattr(eng.db, name, broken)
        for t in range(5, 65, 5):
            await eng.poll_once(NOON + t)
        limits = [value for register, value in eng.wires["wallbox"].writes if register == LIMIT]
        assert limits == [16000] * 3  # at once, then every 30 s

    asyncio.run(main())


def test_the_wallbox_is_left_alone_while_a_test_waits_for_its_timeout(plant):
    """Any request would restart the charger's own timeout: the test would prove nothing."""
    async def main():
        eng = plant()
        await eng.poll_once(NOON)
        polls, writes = eng.wires["wallbox"].polls, list(eng.wires["wallbox"].writes)
        eng.controller.silence_wallbox_until = NOON + 75
        snap = await eng.poll_once(NOON + 60)
        assert eng.wires["wallbox"].polls == polls and eng.wires["wallbox"].writes == writes
        assert snap["wallbox"] is None and snap["pv_w"] == 9000  # the rest is read as always
        await eng.poll_once(NOON + 80)
        assert eng.wires["wallbox"].polls == polls + 1

    asyncio.run(main())


def test_switched_off_control_reads_but_writes_nowhere(plant):
    async def main():
        eng = plant(control=False, mode="now", storage_control=True)
        eng.controller._persist_hold(True)
        for t in range(0, 120, 5):
            snap = await eng.poll_once(NOON + t)
        assert snap["ev_w"] == 6900
        await eng.stop()
        assert [w.writes for w in eng.wires.values()] == [[], [], []]

    asyncio.run(main())


# --- the end --------------------------------------------------------------------------------------
@pytest.mark.parametrize("end", ["stop", "abandon"])
def test_a_stop_hands_the_devices_back_but_a_lost_leadership_touches_nothing(plant, end):
    async def main():
        eng = plant(mode="now", fallback_a=13, storage_control=True)
        eng.wires["roof"].reading["power_w"] = 0
        eng.wires["battery"].reading.update(grid_import_w=7900, grid_export_w=0, discharge_w=200)
        await eng.poll_once(NOON)
        assert eng.wires["wallbox"].writes[-1] == (LIMIT, 16000) and eng.wires["battery"].writes[-1] == (HOLD, 802)
        before = {name: len(w.writes) for name, w in eng.wires.items()}
        await getattr(eng, end)()
        after = {name: w.writes[before[name]:] for name, w in eng.wires.items()}
        if end == "stop":
            # fallback current and the charger's own timeout; the battery is free again
            assert after == {"roof": [], "battery": [(HOLD, 803)], "wallbox": [(LIMIT, 13000), (TIMEOUT, 120)]}
        else:
            assert after == {"roof": [], "battery": [], "wallbox": []}  # another replica controls them already
            assert eng.controller.wallbox is None and eng.controller.storage is None

    asyncio.run(main())


def test_a_stop_during_a_write_test_leaves_the_fallback_current_and_not_that_of_the_test(plant):
    async def main():
        eng = plant(mode="now", fallback_a=13)
        await eng.poll_once(NOON)
        eng.controller.start_test("current", 7, 60)
        for _ in range(20):
            await asyncio.sleep(0)
        wallbox = eng.wires["wallbox"].writes
        assert wallbox[-1] == (LIMIT, 7000)
        await eng.stop()
        assert [value for register, value in wallbox if register == LIMIT][-1] == 13000
        assert not eng.controller.test_running()

    asyncio.run(main())


def test_a_replaced_leader_books_nothing_more(plant):
    """Work that a thread still had for the database when the lock was gone."""
    eng, booked = plant(), []
    eng.publish_live = eng.leading = True
    eng._guarded(booked.append, "as the leader")
    eng.lease_ok = lambda: False  # not proven any more
    eng._guarded(booked.append, "without a proof")
    eng._guarded(booked.append, "the last minutes without a proof", final=True)
    eng.lease_ok = lambda: True
    asyncio.run(eng.abandon())
    eng._guarded(booked.append, "after the hand-over")
    assert booked == ["as the leader"]


@pytest.mark.parametrize("change", ["address", "writes withdrawn", "removed"])
def test_a_changed_wallbox_is_handed_back_before_the_new_one_is_used(plant, change):
    async def main():
        eng = plant(mode="minpv", fallback_a=13)
        eng.wires["roof"].reading["power_w"] = 0
        await eng.poll_once(NOON)
        old = eng.wires["wallbox"]
        assert old.writes[-1] == (LIMIT, 6000)
        devices = eng.settings.get("devices")
        if change == "address":
            devices[2]["host"] = "192.0.2.14"
            eng.wires_by_host["192.0.2.14"] = Wire(READINGS["wallbox"])
        elif change == "writes withdrawn":
            devices[2]["allow_writes"] = False
        else:
            del devices[2]
        eng.settings.set("devices", devices)
        done = len(old.writes)
        for t in (5, 40):
            await eng.poll_once(NOON + t)
        assert [w for w in old.writes[done:] if w[0] == LIMIT] == [(LIMIT, 13000)]
        if change == "address":
            # nothing is known about its behaviour after a timeout: the longest one
            assert eng.wires_by_host["192.0.2.14"].writes[:2] == [(TIMEOUT, 65535), (LIMIT, 6000)]

    asyncio.run(main())


# --- what is reported ------------------------------------------------------------------------------
def reported(eng, category):
    return [r["message"] for r in eng.db.query("SELECT message FROM events WHERE category=? ORDER BY id", (category,))]


def test_a_device_is_reported_once_when_it_fails_and_once_when_it_is_back(plant):
    async def main():
        eng = plant()
        reading = eng.wires["wallbox"].reading
        for i in range(120):
            eng.wires["wallbox"].reading = None if 10 <= i < 60 or 70 <= i < 110 else reading
            await eng.poll_once(NOON + i * 5)
        messages = reported(eng, "device_offline")
        assert [m.split("(")[0].strip() for m in messages] == ["Wallbox ist nicht erreichbar", "Wallbox ist wieder erreichbar"] * 2

    asyncio.run(main())


@pytest.mark.parametrize("lost", [0, 1], ids=["failure", "return"])
def test_a_notice_the_database_did_not_take_comes_in_the_next_round(plant, lost):
    async def main():
        eng, tries = plant(), []
        reading, execute = eng.wires["wallbox"].reading, eng.db.execute

        def busy(sql, params=()):
            if "INSERT INTO events" in sql and params[2] == "device_offline":
                tries.append(params[4])
                if len(tries) == lost + 1:
                    raise sqlite3.OperationalError("database is locked")
            return execute(sql, params)

        eng.db.execute = busy
        for i in range(60):
            eng.wires["wallbox"].reading = None if 10 <= i < 40 else reading
            await eng.poll_once(NOON + i * 5)
        messages = reported(eng, "device_offline")
        assert [m.split("(")[0].strip() for m in messages] == ["Wallbox ist nicht erreichbar", "Wallbox ist wieder erreichbar"]
        assert len(tries) == 3

    asyncio.run(main())


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="BUG HP-16: derselbe Fehlercode der Wallbox wird nur beim ersten Mal gemeldet")
def test_a_fault_of_the_wallbox_is_reported_every_time_it_comes_back(plant):
    async def main():
        eng = plant()
        for i, code in enumerate((0, 16, 16, 0, 0, 16)):
            eng.wires["wallbox"].reading["error_code"] = code
            await eng.poll_once(NOON + i * 5)
        assert reported(eng, "device_error") == ["Wallbox: Fehlercode 16"] * 2

    asyncio.run(main())


# --- the charging session ------------------------------------------------------------------------
def charge(eng, start, seconds, wh_before, watts=6900.0, plugged=True):
    """The car charges with constant power, and the wallbox counts along; returns its counter."""

    async def main():
        wallbox = eng.wires["wallbox"].reading
        for i in range(0, seconds, 5):
            wallbox.update(plugged=plugged, power_w=watts, session_wh=wh_before + watts * i / 3600)
            await eng.poll_once(start + i)
        return wh_before + watts * seconds / 3600

    return asyncio.run(main())


def test_a_charging_session_counts_what_the_wallbox_counted(plant):
    eng = plant(mode="now")
    counted = charge(eng, NOON, 3600, 0)
    # one from the simulator, finished meanwhile: not this one's business
    simulated = eng.db.insert("INSERT INTO ev_sessions (start_ts, end_ts, energy_wh, source) VALUES (?,?,?,'sim')", (NOON + 60, NOON + 120, 5.0))
    charge(eng, NOON + 3600, 10, counted, watts=0.0, plugged=False)
    sessions = {r["id"]: r for r in eng.db.query("SELECT * FROM ev_sessions")}
    assert (sessions[simulated]["end_ts"], sessions.pop(simulated)["energy_wh"]) == (NOON + 120, 5.0)
    [session] = sessions.values()
    assert (session["start_ts"], session["end_ts"]) == (NOON, NOON + 3600)
    assert session["energy_wh"] == pytest.approx(6900, abs=20) and session["max_power_w"] == 6900
    # 9000 W from the roof, 1000 W for the house: all of it came from the sun
    assert session["pv_wh"] == pytest.approx(session["energy_wh"], abs=1) and session["bat_wh"] == 0


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="BUG HP-19: war die Wallbox länger als zehn Minuten nicht erreichbar, fehlt dem Ladevorgang die Energie dieser Zeit")
def test_an_outage_during_a_charge_loses_none_of_its_energy(plant):
    eng = plant(mode="now")
    counted = charge(eng, NOON, 1800, 0)
    # half an hour without a connection: the car goes on charging, the wallbox goes on counting
    counted = charge(eng, NOON + 3600, 1800, counted + 6900 / 2)
    charge(eng, NOON + 5400, 10, counted, watts=0.0, plugged=False)
    [session] = eng.db.query("SELECT * FROM ev_sessions")
    assert session["end_ts"] == NOON + 5400
    assert session["energy_wh"] == pytest.approx(6900 * 1.5, abs=30)


# --- old rows --------------------------------------------------------------------------------------
def fill(db, rows, source="live"):
    """rows: seconds before now -> pv_wh; one table per kind of row that ages."""
    now = int(time.time())
    with db.tx() as conn:
        for age, pv in rows:
            conn.execute("INSERT INTO samples (ts, pv_wh, source) VALUES (?,?,?)", (now - age, pv, source))
            conn.execute("INSERT INTO events (ts, level, category, message, source) VALUES (?,'info','system','x',?)", (now - age, source))


def ages(db, table):
    now = time.time()
    return sorted(round((now - r["ts"]) / 86400, 1) for r in db.query(f"SELECT ts FROM {table}"))


@pytest.mark.parametrize("keep, samples, events", [
    ({"samples_days": 0, "events_days": 0}, [0, 29.9, 30.1, 400], [0, 29.9, 30.1, 400]),  # 0 = for ever
    ({"samples_days": 30, "events_days": 0}, [0, 29.9], [0, 29.9, 30.1, 400]),
    ({"samples_days": 0, "events_days": 30}, [0, 29.9, 30.1, 400], [0, 29.9]),
])
def test_retention_deletes_only_what_is_older(plant, keep, samples, events):
    eng = plant()
    fill(eng.db, [(0, 1), (int(29.9 * 86400), 2), (int(30.1 * 86400), 4), (400 * 86400, 8)])
    eng.db.execute("INSERT INTO daily (day, pv_wh, source) VALUES ('2025-01-01', 15, 'live')")
    eng.settings.set("retention", keep)
    eng.retention()
    assert ages(eng.db, "samples") == samples and ages(eng.db, "events") == events
    assert eng.db.one("SELECT pv_wh FROM daily")["pv_wh"] == 15  # daily totals stay in any case


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="BUG HP-8: weniger als ein ganzer Tag Aufbewahrung löscht alle Fünf-Minuten-Werte")
def test_retention_below_a_day_keeps_the_last_hours(plant):
    from helio.validation import check_setting

    eng = plant()
    value = {"samples_days": 0.5, "events_days": 0}
    try:
        check_setting("retention", value, eng.settings.all())
    except ValueError:
        return  # refusing it is fine as well
    fill(eng.db, [(60, 1), (600, 2), (3600, 4)])
    eng.settings.set("retention", value)
    eng.retention()
    assert ages(eng.db, "samples") == [0, 0, 0]


def record(eng, day, source, pv_wh):
    """An hour of five-minute rows around noon, and what belongs to it."""
    start = int(datetime.fromisoformat(f"{day}T12:00:00").replace(tzinfo=BERLIN).timestamp()) + (3600 if source == "sim" else 0)
    for i in range(12):
        write_sample(eng.db, {"ts": start + i * 300, "pv_wh": pv_wh / 12, "load_wh": pv_wh / 12, "source": source}, {"roof": (pv_wh / 12, 0)})
    refresh_day(eng.db, day, eng.zone)
    eng.db.execute("INSERT INTO events (ts, level, category, message, source) VALUES (?,'info','system','x',?)", (start, source))
    eng.db.execute("INSERT INTO ev_sessions (start_ts, end_ts, mode, energy_wh, source) VALUES (?,?,'pv',1,?)", (start, start + 60, source))


def test_purging_the_simulation_keeps_every_measured_value(plant):
    eng = plant()
    record(eng, "2026-06-01", "sim", 5000)
    record(eng, "2026-06-02", "live", 700)
    eng.purge_source("sim")
    for table in ("samples", "inverter_samples", "events", "ev_sessions", "daily", "inverter_daily"):
        assert {r["source"] for r in eng.db.query(f"SELECT source FROM {table}")} == {"live"}, table
    assert eng.stats.month("2026-06")["totals"]["pv_wh"] == pytest.approx(700)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="BUG HP-7: am Tag des Wechsels bleiben die simulierten Werte nach dem Löschen in den Tages- und Monatssummen")
def test_purging_the_simulation_corrects_the_day_of_the_change(plant):
    eng = plant()
    record(eng, "2026-06-01", "sim", 5000)
    record(eng, "2026-06-01", "live", 700)
    assert eng.stats.month("2026-06")["totals"]["pv_wh"] == pytest.approx(5700)
    eng.purge_source("sim")
    assert eng.stats.month("2026-06")["totals"]["pv_wh"] == pytest.approx(700)
