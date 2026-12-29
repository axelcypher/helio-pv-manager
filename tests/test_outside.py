"""What Helio sends out and fetches: messages arrive over every channel, a dead service costs no
message and no price, and no secret ends up in the log."""

import asyncio
import json
import subprocess
import sys
import textwrap
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

import helio.engine as engine_module
from helio.config import Config
from helio.db import Database
from helio.energy import write_sample
from helio.engine import Engine
from helio.settings import Settings

BERLIN = ZoneInfo("Europe/Berlin")
TOKEN, WEBHOOK = "123456789:AAH" + "x" * 32, "https://discord.example/api/webhooks/1/geheim"
CHANNELS = {"telegram": {"enabled": True, "token": TOKEN, "chat_id": "7"}, "discord": {"enabled": True, "webhook": WEBHOOK}, "rules": {"device_offline": True, "weekly_report": True, "charge_end": False}}


class Internet:
    """Answers every request of httpx and keeps it; a host in `down` refuses the connection."""

    def __init__(self, monkeypatch):
        self.requests, self.delivered, self.down, self.answers = [], [], set(), {}
        real = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw, transport=httpx.MockTransport(self.answer)))

    def answer(self, request):
        self.requests.append(request)
        if request.url.host in self.down:
            raise httpx.ConnectError("Connection refused")
        self.delivered.append((request.url.host, request.content.decode()))
        return httpx.Response(200, json=self.answers.get(request.url.host, {}))

    def hosts(self):
        return [r.url.host for r in self.requests]


@pytest.fixture
def internet(monkeypatch):
    return Internet(monkeypatch)


@pytest.fixture
def engine(tmp_path):
    cfg = Config(data_dir=str(tmp_path), simulation=False, fetch_prices=True, fetch_weather=False, timezone="Europe/Berlin")
    db = Database(":memory:")
    eng = Engine(cfg, db, Settings(db, cfg))
    eng.settings.set("notifications", CHANNELS)
    return eng


# --- messages ---------------------------------------------------------------------------------
def test_a_message_goes_to_every_channel_even_if_one_is_down(engine, internet):
    internet.down = {"api.telegram.org"}
    results = asyncio.run(engine.notifier.notify("device_offline", "Wallbox", "ist nicht erreichbar"))
    assert results == {"telegram": "Fehler: ConnectError", "discord": "ok"}
    assert internet.hosts() == ["discord.example", "api.telegram.org"]
    assert json.loads(internet.requests[0].content) == {"content": "**Wallbox**\nist nicht erreichbar"}
    assert internet.requests[1].url.path == f"/bot{TOKEN}/sendMessage"


def test_a_rule_that_is_off_and_a_second_instance_send_nothing(engine, internet):
    assert asyncio.run(engine.notifier.notify("charge_end", "x", "y")) == {}
    engine.notifier.config = Config(notify=False)
    assert asyncio.run(engine.notifier.notify("device_offline", "x", "y")) == {}
    assert internet.requests == []


class Jumping(asyncio.SelectorEventLoop):
    """An event loop where waiting costs no time: the clock jumps to whatever is due next."""

    def __init__(self, start):
        super().__init__()
        self.now = start
        self._clock_resolution = 0.001  # the default is lost in the digits of a date
        look = self._selector.select

        def select(timeout=None):
            found = look(0)
            if not found and timeout:
                self.now += timeout
            return found

        self._selector.select = select

    def time(self):
        return self.now


def play(monkeypatch, internet, start, back, main):
    """Runs `main` from the local time `start` on; until `back` no messenger can be reached."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(asyncio.get_running_loop().time(), tz)

    async def inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    begin, end = (datetime.fromisoformat(t).replace(tzinfo=BERLIN).timestamp() for t in (start, back))
    monkeypatch.setattr(engine_module, "datetime", Clock)
    monkeypatch.setattr(asyncio, "to_thread", inline)
    internet.down = {"api.telegram.org", "discord.example"}
    with asyncio.Runner(loop_factory=lambda: Jumping(begin)) as runner:
        runner.get_loop().call_at(end, internet.down.clear)
        runner.run(main())
    assert internet.requests and not internet.down  # it was tried while nothing worked, and then everything did


def test_a_message_is_sent_again_after_a_failure(engine, internet, monkeypatch):
    async def main():
        await engine.event("warning", "device_offline", "Wallbox ist nicht erreichbar", "wallbox")
        await asyncio.sleep(2 * 3600)

    play(monkeypatch, internet, "2026-11-12T12:00", "2026-11-12T12:02", main)
    assert sorted(host for host, _ in internet.delivered) == ["api.telegram.org", "discord.example"]


def test_the_weekly_report_is_tried_again(engine, internet, monkeypatch):
    """Due on Sunday at 21:30; the messengers are back at 21:33."""

    async def main():
        def stop():
            engine.leading = False

        engine.leading = True
        asyncio.get_running_loop().call_later(2 * 3600, stop)
        await engine._daily_loop()

    play(monkeypatch, internet, "2026-11-15T21:29:05", "2026-11-15T21:33", main)
    # it arrives, and once over every channel, not every minute
    assert sorted(host for host, text in internet.delivered if "Wochenbilanz" in text) == ["api.telegram.org", "discord.example"]


# --- the log ----------------------------------------------------------------------------------
def test_no_secret_is_written_to_the_log(tmp_path):
    """The logging as `python -m helio` sets it up, and one message over every channel."""
    script = f"""
        import asyncio, httpx, helio.__main__ as start
        from helio.config import Config
        from helio.notify import Notifier
        real = httpx.AsyncClient
        httpx.AsyncClient = lambda **kw: real(**kw, transport=httpx.MockTransport(lambda request: httpx.Response(200, json={{}})))
        start.create_app = lambda config: type("App", (), {{"state": type("State", (), {{"engine": None}})}})
        start.Server.run = lambda self: None
        start.main()
        print(asyncio.run(Notifier(Config(), lambda: {CHANNELS!r}).notify("device_offline", "Wallbox", "weg")))
    """
    done = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)], capture_output=True, text=True, timeout=60, env={"HELIO_DATA_DIR": str(tmp_path), "PYTHONPATH": ":".join(sys.path)})
    assert done.returncode == 0 and "{'discord': 'ok', 'telegram': 'ok'}" in done.stdout, done.stderr
    assert TOKEN not in done.stderr and "geheim" not in done.stderr


def test_a_refused_forecast_does_not_write_the_place_to_the_log(engine, monkeypatch, caplog):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**kw, transport=httpx.MockTransport(lambda request: httpx.Response(400))))

    async def sleep(seconds):
        engine.leading = False

    monkeypatch.setattr(engine_module.asyncio, "sleep", sleep)
    engine.config = replace(engine.config, fetch_weather=True)
    engine.settings.set("site", {"lat": 12.345, "lon": 6.789})
    engine.settings.set("roofs", [{"id": "a", "name": "Dach", "kwp": 5.0, "tilt": 30, "azimuth": 180, "inputs": []}])
    engine.leading = True
    asyncio.run(engine._weather_loop())
    warnings = [r.getMessage() for r in caplog.records if r.name.startswith("helio")]
    assert warnings == ["Wetterprognose nicht abrufbar: HTTP 400", "Ertragserwartung (PVGIS) nicht abrufbar: HTTP 400"]


# --- prices -----------------------------------------------------------------------------------
def quarter_hours(first, last, price=80.0):
    stamps = list(range(first, last, 900))
    return {"unix_seconds": stamps, "price": [price] * len(stamps)}


def test_a_price_service_that_is_down_is_asked_again_soon(engine, internet, monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        internet.down = set()
        engine.leading = len(waits) < 2

    noon = int(datetime(2026, 6, 15, 12, tzinfo=BERLIN).timestamp())
    internet.answers["api.energy-charts.info"] = quarter_hours(noon, noon + 3600)
    internet.down = {"api.energy-charts.info"}
    monkeypatch.setattr(engine_module.asyncio, "sleep", sleep)
    engine.leading = True
    asyncio.run(engine._price_loop())
    assert waits == [300, 3600] and engine.price_status["count"] == 4 and engine.price_status["error"] is None
    assert engine.db.one("SELECT COUNT(*) AS n, MIN(eur_mwh) AS p FROM prices") == {"n": 4, "p": 80.0}


def test_prices_missed_during_an_outage_are_fetched_later(engine, internet, monkeypatch):
    """Consumption of the last ten days is there (estimated from the counters), its prices are not."""

    async def sleep(seconds):
        engine.leading = False

    now = datetime.now(BERLIN)
    for hours in range(10 * 24):
        write_sample(engine.db, {"ts": int(now.timestamp()) // 300 * 300 - hours * 3600, "import_wh": 100.0, "load_wh": 100.0, "source": "estimate"})
    monkeypatch.setattr(engine_module.asyncio, "sleep", sleep)
    engine.leading = True
    asyncio.run(engine._price_loop())
    asked = [str(r.url.params.get("start")) for r in internet.requests if r.url.host == "api.energy-charts.info"]
    assert asked
    assert min(asked) <= datetime.fromtimestamp(now.timestamp() - 9 * 86400, BERLIN).date().isoformat()


def test_prices_of_the_past_are_asked_for_once_a_day_not_every_hour(engine, internet, monkeypatch):
    """The service has none for them: asking every hour would not change that."""
    rounds = []

    async def sleep(seconds):
        rounds.append(seconds)
        engine.leading = len(rounds) < 3

    now = int(datetime.now(BERLIN).timestamp())
    write_sample(engine.db, {"ts": (now - 40 * 86400) // 300 * 300, "import_wh": 100.0, "source": "live"})  # too old
    write_sample(engine.db, {"ts": (now - 5 * 86400) // 300 * 300, "import_wh": 100.0, "source": "live"})
    monkeypatch.setattr(engine_module.asyncio, "sleep", sleep)
    engine.leading = True
    asyncio.run(engine._price_loop())
    today = datetime.now(BERLIN).date()
    asked = [(today - datetime.fromisoformat(str(r.url.params["start"])).date()).days for r in internet.requests]
    assert rounds == [3600] * 3 and asked == [1, 5, 1, 1]
