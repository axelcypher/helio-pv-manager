import asyncio

from sonnenwerk.config import Config
from sonnenwerk.db import Database
from sonnenwerk.engine import Engine
from sonnenwerk.settings import Settings


def _engine(tmp_path):
    cfg = Config(data_dir=str(tmp_path), simulation=True, fetch_prices=False, simulator_port=1)
    db = Database(":memory:")
    return Engine(cfg, db, Settings(db, cfg))


def test_wallbox_change_resets_fallback_and_rebuild_waits_for_test(tmp_path):
    async def main():
        eng = _engine(tmp_path)
        await eng._build_drivers()
        eng.settings.set("charging", {"fallback_verified": True, "timeout_safe": True})
        restores = []

        async def restore():
            restores.append(1)

        eng.controller.restore = restore
        # an unrelated device edit: no restore, verification kept
        devices = eng.settings.get("devices")
        devices[0]["name"] = "SB links"
        eng.settings.set("devices", devices)
        await eng._build_drivers()
        assert restores == [] and eng.settings.get("charging")["fallback_verified"]
        # another wallbox address: restore the old one, test must be repeated
        devices = eng.settings.get("devices")
        next(d for d in devices if d["kind"] == "abb_terra_ac")["port"] = 1599
        eng.settings.set("devices", devices)
        # ... but not while a test runs
        eng.controller.test_running = lambda: True
        eng.drivers_before = list(eng.drivers)
        await eng.poll_once()
        assert eng._rebuild and eng.drivers == eng.drivers_before
        eng.controller.test_running = lambda: False
        await eng._build_drivers()
        charging = eng.settings.get("charging")
        assert restores == [1] and not charging["fallback_verified"] and charging["timeout_safe"] is None
        for d in eng.drivers:
            d.close()

    asyncio.run(main())


def test_fallback_result_is_stored(tmp_path):
    eng = _engine(tmp_path)
    eng._fallback_result({"fallback_verified": False, "timeout_safe": True})
    c = eng.settings.get("charging")
    assert c["fallback_verified"] is False and c["timeout_safe"] is True
