"""Vehicle adapter helio-obd: read-only HTTP driver that may sleep most of the day."""

import asyncio
import json

import httpx

from helio.config import Config
from helio.db import Database
from helio.devices import HelioObd, make_driver
from helio.engine import Engine
from helio.settings import Settings, default_devices, simulated_devices

STATE = {
    "fw": "0.1.2", "volts": 13.8, "car_awake": True,
    "soc": {"value": 72.5, "time": 1796424742, "raw": "62 01 00", "error": ""},
    "discovery": {"enabled": False},
}


def _driver(handler):
    conf = {"id": "car", "name": "Auto", "kind": "helio_obd", "host": "10.0.0.31", "port": 8080, "enabled": True}
    return HelioObd(conf, transport=httpx.MockTransport(handler))


def test_poll_maps_the_adapter_state():
    seen = []

    def handler(request):
        seen.append((request.method, str(request.url)))
        return httpx.Response(200, json=STATE)

    v = asyncio.run(_driver(handler).poll())
    assert seen == [("GET", "http://10.0.0.31:8080/api/state")]  # read-only: one GET, nothing else
    assert v["soc"] == 72.5 and v["soc_time"] == 1796424742 and v["car_awake"] is True
    assert v["board_volts"] == 13.8 and v["firmware"] == "0.1.2" and v["discovery"] is False


def test_poll_ignores_implausible_or_missing_values():
    def handler(request):
        return httpx.Response(200, json={"soc": {"value": 140, "time": None}, "volts": "x"})

    v = asyncio.run(_driver(handler).poll())
    assert v["soc"] is None and v["soc_time"] is None and v["board_volts"] is None


def test_update_never_waits_for_the_adapter_and_keeps_the_last_value():
    async def main():
        answer = {"ok": True}

        async def handler(request):
            await asyncio.sleep(0.05)  # a slow adapter: update() must not wait for it
            if not answer["ok"]:
                raise httpx.ConnectTimeout("asleep")
            return httpx.Response(200, json=STATE)

        d = _driver(handler)
        d.MIN_INTERVAL_S = 0.0
        st = await d.update()
        assert not st.online  # returned at once, the request runs in the background
        await d._task
        assert d.state.online and d.state.values["soc"] == 72.5 and d.state.last_ok
        answer["ok"] = False  # the car rests, the adapter sleeps
        await d.update()
        await d._task
        assert not d.state.online and d.state.values["soc"] == 72.5  # last value kept
        assert d.state.last_error
        d.close()

    asyncio.run(main())


def test_update_asks_at_most_every_interval():
    calls = []

    async def main():
        def handler(request):
            calls.append(1)
            return httpx.Response(200, json=STATE)

        d = _driver(handler)
        for _ in range(5):
            await d.update()
            if d._task:
                await d._task
        d.close()

    asyncio.run(main())
    assert len(calls) == 1  # MIN_INTERVAL_S = 30 s


def test_default_port_is_8080():
    d = HelioObd({"id": "car", "kind": "helio_obd", "host": "10.0.0.31", "enabled": True})
    assert d.url == "http://10.0.0.31:8080/api/state"
    assert next(x for x in default_devices() if x["kind"] == "helio_obd")["port"] == 8080


def test_needs_a_host_and_is_not_simulated():
    assert make_driver({"id": "car", "kind": "helio_obd", "host": "", "enabled": True}) is None
    assert any(d["kind"] == "helio_obd" and not d["enabled"] for d in default_devices())
    assert not any(d["kind"] == "helio_obd" for d in simulated_devices("127.0.0.1"))


def _engine(tmp_path):
    cfg = Config(data_dir=str(tmp_path), simulation=True, fetch_prices=False, simulator_port=1)
    db = Database(":memory:")
    return Engine(cfg, db, Settings(db, cfg))


def test_snapshot_shows_the_car_and_sleeping_raises_no_notice(tmp_path):
    async def main():
        eng = _engine(tmp_path)
        d = _driver(lambda r: httpx.Response(200, json=STATE))
        d.state.values = {"soc": 64.0, "soc_time": 1796420000}
        d.state.online = False  # asleep since the last charge
        d.state.last_error = "asleep"
        eng.drivers = [d]
        snap = eng._snapshot(1796424742.0)
        assert snap["vehicle"]["soc"] == 64.0 and snap["vehicle"]["online"] is False
        assert snap["ev_w"] == 0.0 and snap["has_data"] is False  # no effect on the balance
        for _ in range(10):  # far beyond OFFLINE_AFTER
            await eng._device_events()
        events = eng.db.query("SELECT category, message FROM events")
        assert not any(e["category"] == "device_offline" for e in events)
        start = next(e["message"] for e in events if e["category"] == "system")
        assert "0 von 0 Geräten" in start  # the sleeping adapter is not counted

    asyncio.run(main())


def test_snapshot_without_adapter_has_no_vehicle(tmp_path):
    eng = _engine(tmp_path)
    eng.drivers = []
    assert eng._snapshot(1796424742.0)["vehicle"] is None
    json.dumps(eng._snapshot(1796424742.0))  # stays serialisable for the live stream


def _car(id_, online=True, awake=True, soc=50.0):
    d = HelioObd({"id": id_, "name": id_, "kind": "helio_obd", "host": "10.0.0.31", "enabled": True})
    d.state.values = {"soc": soc, "soc_time": 1796420000, "car_awake": awake}
    d.state.online = online
    d.state.last_ok = 1796424740.0 if online else None
    return d


def _wallbox(plugged, charging=None):
    from helio.devices import AbbTerraAC

    w = AbbTerraAC({"id": "wb", "name": "Wallbox", "kind": "abb_terra_ac", "host": "127.0.0.1", "port": 1, "enabled": True})
    w.state.online = True
    charging = plugged if charging is None else charging
    w.state.values = {"plugged": plugged, "charging": charging, "power_w": 3000.0 if charging else 0.0}
    return w


def test_snapshot_lists_every_car_and_marks_the_one_at_the_wallbox(tmp_path):
    eng = _engine(tmp_path)
    eng.drivers = [_car("car1", soc=64.0), _car("zweitwagen", online=False, awake=False, soc=80.0), _wallbox(True)]
    snap = eng._snapshot(1796424742.0)
    cars = {v["id"]: v for v in snap["vehicles"]}
    assert cars["car1"]["at_wallbox"] is True and cars["car1"]["soc"] == 64.0
    assert cars["zweitwagen"]["at_wallbox"] is False and cars["zweitwagen"]["soc"] == 80.0  # last value kept
    assert snap["vehicle"]["id"] == "car1"  # first adapter, for older clients
    json.dumps(snap)


def test_no_car_is_marked_when_nothing_is_plugged_in_or_two_cars_are_awake(tmp_path):
    eng = _engine(tmp_path)
    eng.drivers = [_car("car1"), _wallbox(False)]
    assert not any(v["at_wallbox"] for v in eng._snapshot(1796424742.0)["vehicles"])
    eng.drivers = [_car("car1"), _wallbox(True, charging=False)]  # plugged in, full or paused
    assert not any(v["at_wallbox"] for v in eng._snapshot(1796424742.0)["vehicles"])
    eng.drivers = [_car("car1")]  # no wallbox (or not read during a test)
    assert not any(v["at_wallbox"] for v in eng._snapshot(1796424742.0)["vehicles"])
    eng.drivers = [_car("car1", awake=False), _wallbox(True)]  # adapter answers, car asleep
    assert not any(v["at_wallbox"] for v in eng._snapshot(1796424742.0)["vehicles"])
    eng.drivers = [_car("car1"), _car("zweitwagen"), _wallbox(True)]
    assert not any(v["at_wallbox"] for v in eng._snapshot(1796424742.0)["vehicles"])  # ambiguous
    eng.drivers = [_car("car1", online=False), _wallbox(True)]
    assert not any(v["at_wallbox"] for v in eng._snapshot(1796424742.0)["vehicles"])  # adapter asleep: another car


def test_snapshot_without_adapter_has_an_empty_vehicle_list(tmp_path):
    eng = _engine(tmp_path)
    eng.drivers = []
    assert eng._snapshot(1796424742.0)["vehicles"] == []


def test_the_car_at_the_wallbox_is_marked_even_without_a_value(tmp_path):
    eng = _engine(tmp_path)
    eng.drivers = [_car("car1", soc=None), _wallbox(True)]
    car = eng._snapshot(1796424742.0)["vehicles"][0]
    assert car["at_wallbox"] is True and car["soc"] is None  # formula not set up yet


def test_no_car_is_marked_during_a_wallbox_test_or_with_an_old_answer(tmp_path):
    eng = _engine(tmp_path)
    eng.drivers = [_car("car1"), _wallbox(True)]
    eng.controller.silence_wallbox_until = 1796424742.0 + 60  # fallback test: wallbox not read
    assert not any(v["at_wallbox"] for v in eng._snapshot(1796424742.0)["vehicles"])
    eng.controller.silence_wallbox_until = 0.0
    assert eng._snapshot(1796424742.0)["vehicles"][0]["at_wallbox"] is True
    assert eng._snapshot(1796424742.0 + 120)["vehicles"][0]["at_wallbox"] is False  # answer 2 min old


NO_FORMULA = {**STATE, "soc": {"value": None, "time": None, "raw": "", "error": ""}}
PROBES = [
    {"name": "probe_1", "last_time": 1796420000, "last_answer": "62 01 00 00 A0 00"},
    {"name": "obd_015b", "last_time": 1796421000, "last_answer": "41 5B A3"},
]


def _probe_driver(probes, conf_extra=None):
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        if request.url.path == "/api/probes":
            return httpx.Response(200, json=probes)
        return httpx.Response(200, json=NO_FORMULA)

    conf = {"id": "car", "name": "Auto", "kind": "helio_obd", "host": "10.0.0.31", "port": 8080, "enabled": True, **(conf_extra or {})}
    return HelioObd(conf, transport=httpx.MockTransport(handler)), seen


def test_without_adapter_formula_helio_estimates_from_pid_015b():
    d, seen = _probe_driver(PROBES)
    v = asyncio.run(d.poll())
    assert seen == [("GET", "/api/state"), ("GET", "/api/probes")]  # still read-only
    assert v["soc"] == 63.9 and v["soc_estimated"] is True  # 0xA3 * 100 / 255
    assert v["soc_time"] == 1796421000


def test_formula_from_settings_replaces_the_default():
    formula = {"probe": "probe_1", "byte_index": 4, "byte_count": 1, "scale": 0.5, "offset": -5}
    d, _ = _probe_driver(PROBES, {"soc_formula": formula})
    v = asyncio.run(d.poll())
    assert v["soc"] == 75.0 and v["soc_estimated"] and v["soc_time"] == 1796420000


def test_adapter_value_wins_and_probes_are_not_asked():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=STATE)

    v = asyncio.run(_driver(handler).poll())
    assert seen == ["/api/state"] and v["soc"] == 72.5 and v["soc_estimated"] is False


def test_no_usable_answer_leaves_the_value_empty():
    for probes in ([], [{"name": "obd_015b", "last_answer": "7F 01 12"}], [{"name": "obd_015b", "last_answer": "41 5B"}], "x"):
        d, _ = _probe_driver(probes)
        v = asyncio.run(d.poll())
        assert v["soc"] is None and v["soc_estimated"] is False


def test_compute_soc_matches_the_firmware_rule():
    f = {"byte_index": 2, "byte_count": 2, "scale": 0.1, "offset": 0}
    assert HelioObd.compute_soc(f, "62 01 02 58") == 60.0  # 0x0258 = 600
    assert HelioObd.compute_soc(f, "62 01 FF FF") is None  # implausible
    assert HelioObd.compute_soc(f, "zz") is None


def test_settings_validate_the_soc_formula():
    import pytest

    from helio.validation import Invalid, check_devices

    base = {"id": "car", "kind": "helio_obd", "host": "", "port": 8080, "enabled": False}
    check_devices([{**base, "soc_formula": {"probe": "probe_1", "byte_index": 4, "byte_count": 1, "scale": 0.5, "offset": -5}}])
    check_devices([{**base, "soc_formula": None}])
    with pytest.raises(Invalid):  # a custom formula needs its own scale and offset
        check_devices([{**base, "soc_formula": {"probe": "probe_1", "byte_index": 4}}])
    for bad in ({"probe": "x;y", "byte_index": 1, "scale": 1, "offset": 0}, {"probe": "a", "byte_index": 99, "scale": 1, "offset": 0}, {"probe": "a", "byte_index": 1, "byte_count": 3, "scale": 1, "offset": 0}, {"probe": "a", "byte_index": 1, "scale": "1", "offset": 0}, {"probe": "a", "byte_index": 1, "scale": 1, "offset": 0, "x": 1}):
        with pytest.raises(Invalid):
            check_devices([{**base, "soc_formula": bad}])


def test_compute_soc_clamps_and_rejects_negative_answers():
    f = {"byte_index": 2, "byte_count": 1, "scale": 1.0, "offset": 0.5}
    assert HelioObd.compute_soc(f, "41 5B 64") == 100.0  # 100.5 -> 100
    assert HelioObd.compute_soc({**f, "offset": -1.0}, "41 5B 00") == 0.0  # -1 -> 0
    assert HelioObd.compute_soc(f, "7F 01 12") is None


def test_broken_probes_answer_never_takes_the_adapter_offline():
    for body in (b"not json", b'[{"name": "obd_015b", "last_answer": "41 5B A3", "last_time": Infinity}]'):
        def handler(request, body=body):
            if request.url.path == "/api/probes":
                return httpx.Response(200, content=body)
            return httpx.Response(200, json=NO_FORMULA)

        d = HelioObd({"id": "car", "kind": "helio_obd", "host": "10.0.0.31"}, transport=httpx.MockTransport(handler))
        v = asyncio.run(d.poll())
        assert v["car_awake"] is True  # state still read
        if b"Infinity" in body:
            assert v["soc"] == 63.9 and v["soc_time"] is None
        else:
            assert v["soc"] is None


def test_out_of_range_adapter_value_falls_back_to_the_estimate():
    def handler(request):
        if request.url.path == "/api/probes":
            return httpx.Response(200, json=PROBES)
        return httpx.Response(200, json={**STATE, "soc": {"value": 140}})

    v = asyncio.run(_driver(handler).poll())
    assert v["soc"] == 63.9 and v["soc_estimated"] is True
