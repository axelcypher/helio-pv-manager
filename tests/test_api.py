from fastapi.testclient import TestClient

from helio.app import create_app
from helio.config import Config


def make(tmp_path, **kw):
    cfg = Config(data_dir=str(tmp_path), simulation=True, fetch_prices=False, **kw)
    return TestClient(create_app(cfg, start_engine=False), headers={"X-Helio": "1"})


def test_health_and_settings(tmp_path):
    with make(tmp_path) as c:
        r = c.get("/health")
        assert r.status_code == 200 and r.json()["status"] == "ok"
        s = c.get("/api/settings").json()
        assert s["meta"]["simulation"] is True
        assert len(s["settings"]["devices"]) == 4
        assert c.get("/api/me").json()["auth"] == "none"


def test_charging_validation(tmp_path):
    with make(tmp_path) as c:
        assert c.put("/api/charging", json={"mode": "now"}).json()["settings"]["mode"] == "now"
        assert c.put("/api/charging", json={"mode": "turbo"}).status_code == 400
        assert c.put("/api/charging", json={"min_a": 3}).status_code == 400
        assert c.put("/api/charging", json={"comm_timeout_s": 5}).status_code == 400
        assert c.put("/api/charging", json={"evil": 1}).status_code == 400


TOKEN = "123456789:AAH" + "x" * 32


def test_secrets_are_masked(tmp_path):
    with make(tmp_path) as c:
        c.put("/api/settings/notifications", json={"telegram": {"enabled": True, "token": TOKEN, "chat_id": "1"}})
        pub = c.get("/api/settings").json()["settings"]["notifications"]["telegram"]
        assert pub["token"] != TOKEN
        # sending the mask back keeps the stored value
        c.put("/api/settings/notifications", json={"telegram": pub})
        assert c.app.state.settings.get("notifications")["telegram"]["token"] == TOKEN


def test_tariff_marks_user_set_and_history(tmp_path):
    with make(tmp_path) as c:
        t = c.put("/api/settings/tariff", json={"import_mode": "fixed", "import_ct": 32.5}).json()["settings"]["tariff"]
        assert t["user_set"] and t["import_ct"] == 32.5
        assert c.get("/api/history/day?date=2026-06-01").json()["period"] == "day"
        assert c.get("/api/history/month?month=2026-06").json()["period"] == "month"
        assert c.get("/api/history/year?year=2026").status_code == 200
        assert c.get("/api/history/total").status_code == 200
        assert c.get("/api/history/day?date=kaputt").status_code == 400


def test_oidc_requires_login(tmp_path):
    with make(tmp_path, auth_mode="oidc", oidc_client_id="x", secret_key="k" * 32, oidc_discovery_url="https://example.invalid/.well-known/openid-configuration") as c:
        assert c.get("/api/live").status_code == 401
        assert c.get("/health").status_code == 200
        r = c.get("/", follow_redirects=False)
        assert r.status_code in (302, 307) and "/auth/login" in r.headers["location"]


def test_csrf_header_required(tmp_path):
    cfg = Config(data_dir=str(tmp_path), simulation=True, fetch_prices=False)
    with TestClient(create_app(cfg, start_engine=False)) as c:
        assert c.post("/api/system/retention").status_code == 403
        assert c.put("/api/charging", json={"mode": "now"}).status_code == 403
        assert c.get("/api/charging").status_code == 200


def test_settings_types_are_checked(tmp_path):
    with make(tmp_path) as c:
        assert c.put("/api/charging", json={"fallback_a": 3}).status_code == 400
        assert c.put("/api/charging", json={"fallback_a": "16"}).status_code == 400
        assert c.put("/api/charging", json={"voltage": 0}).status_code == 400
        assert c.put("/api/charging", json={"fallback_verified": True}).status_code == 400
        assert c.put("/api/charging", json={"mode": "off"}).status_code == 409  # not verified yet
        assert c.put("/api/settings/tariff", json="billig").status_code == 400
        assert c.put("/api/settings/tariff", json={"import_ct": "30"}).status_code == 400
        assert c.put("/api/settings/retention", json=[1]).status_code == 400
        assert c.put("/api/settings/devices", json=[{"id": "x", "kind": "sma_inverter", "port": "502"}]).status_code == 400
        assert c.put("/api/settings/devices", json=["x"]).status_code == 400
        assert c.get("/api/history/year?year=0").status_code == 422


def test_safety_override_unlocks_off(tmp_path):
    with make(tmp_path) as c:
        assert c.put("/api/charging", json={"mode": "off"}).status_code == 409
        r = c.put("/api/charging", json={"safety_override": True}).json()
        assert r["pause_allowed"] and not r["settings"]["fallback_verified"]
        assert c.put("/api/charging", json={"mode": "off"}).json()["settings"]["mode"] == "off"
        # switching the override off while "Aus" is on would leave a mode nobody may choose
        assert c.put("/api/charging", json={"safety_override": False}).status_code == 409
        c.put("/api/charging", json={"mode": "pv"})
        r = c.put("/api/charging", json={"safety_override": False}).json()
        assert not r["pause_allowed"] and not r["settings"]["safety_override"]
        assert c.put("/api/charging", json={"safety_override": "ja"}).status_code == 400


def test_write_test_refused_without_wallbox_and_not_stuck(tmp_path):
    with make(tmp_path) as c:
        r = c.post("/api/charging/test", json={"kind": "current", "amps": 8, "duration": 10})
        assert r.status_code == 409
        assert c.get("/api/charging").json()["state"]["test"] is None


def test_oidc_incomplete_refuses_to_start(tmp_path):
    import pytest

    with pytest.raises(SystemExit):
        create_app(Config(data_dir=str(tmp_path), auth_mode="oidc", fetch_prices=False), start_engine=False)


def test_notify_error_hides_token():
    import httpx

    from helio.notify import _safe_error

    req = httpx.Request("POST", "https://api.telegram.org/botSECRET/sendMessage")
    exc = httpx.HTTPStatusError("bad for url https://api.telegram.org/botSECRET/sendMessage", request=req, response=httpx.Response(401, request=req))
    assert "SECRET" not in _safe_error(exc)
    assert "SECRET" not in _safe_error(RuntimeError("x https://api.telegram.org/botSECRET/y"))


def test_simulated_device_list_is_kept_apart(tmp_path):
    with make(tmp_path) as c:
        devs = c.get("/api/settings").json()["settings"]["devices"]
        devs[0]["name"] = "Sim-Name"
        assert c.put("/api/settings/devices", json=devs).status_code == 200
    real = Config(data_dir=str(tmp_path), simulation=False, fetch_prices=False)
    with TestClient(create_app(real, start_engine=False), headers={"X-Helio": "1"}) as c:
        devs = c.get("/api/settings").json()["settings"]["devices"]
        assert devs[0]["host"] == "" and devs[0]["name"] == "Wechselrichter"  # neutral default list


def test_validation_rejects_implausible_values(tmp_path):
    with make(tmp_path) as c:
        assert c.put("/api/charging", json={"phases": 3.5}).status_code == 400
        assert c.put("/api/charging", json={"timeout_safe": True}).status_code == 400
        assert c.put("/api/settings/tariff", json={"import_ct": 325}).status_code == 400  # lost comma
        bad = {"discord": {"enabled": True, "webhook": "https://example.org/api/webhooks/1/x"}}
        assert c.put("/api/settings/notifications", json=bad).status_code == 400
        ok = {"discord": {"enabled": False, "webhook": "https://discord.com/api/webhooks/123/abc_DEF-1"}}
        assert c.put("/api/settings/notifications", json=ok).status_code == 200
        assert c.post("/api/charging/test", json={"kind": "current", "amps": 30}).status_code == 400


def test_charging_settings_apart_in_simulation(tmp_path):
    from helio.db import Database
    from helio.settings import Settings

    db = Database(str(tmp_path / "x.db"))
    sim = Settings(db, Config(data_dir=str(tmp_path), simulation=True))
    sim.set("charging", {"fallback_verified": True, "storage_control": True})
    live = Settings(db, Config(data_dir=str(tmp_path), simulation=False))
    assert not live.get("charging")["fallback_verified"] and not live.get("charging")["storage_control"]
    # a key removed from the defaults does not block saving
    db.execute("UPDATE settings SET value=? WHERE key='charging@sim'", ('{"mode": "now", "old_key": 1}',))
    fresh = Settings(db, Config(data_dir=str(tmp_path), simulation=True))
    assert "old_key" not in fresh.get("charging")


def test_legacy_env_names(monkeypatch):
    import importlib, os
    monkeypatch.setenv("SONNENWERK_POLL_INTERVAL", "7")
    monkeypatch.delenv("HELIO_POLL_INTERVAL", raising=False)
    import helio.config as config
    importlib.reload(config)
    try:
        assert config.Config().poll_interval == 7.0
    finally:
        os.environ.pop("HELIO_POLL_INTERVAL", None)
        importlib.reload(config)


def test_legacy_database_is_moved(tmp_path, monkeypatch):
    from helio.config import Config
    (tmp_path / "sonnenwerk.db").write_bytes(b"x")
    (tmp_path / "sonnenwerk.db-wal").write_bytes(b"w")
    monkeypatch.setenv("HELIO_DATA_DIR", str(tmp_path))
    path = Config().db_path
    assert path.endswith("helio.db") and (tmp_path / "helio.db").read_bytes() == b"x"
    assert (tmp_path / "helio.db-wal").exists() and not (tmp_path / "sonnenwerk.db").exists()


def test_battery_host_is_never_polled(tmp_path, monkeypatch):
    monkeypatch.setenv("HELIO_BLOCKED_HOSTS", "192.0.2.50, 192.0.2.90")
    from helio.devices import make_driver
    from helio.settings import Settings
    from helio.validation import Invalid, check_devices
    from helio.config import Config
    from helio.db import Database
    import json, pytest
    conf = {"id": "wallbox", "name": "W", "kind": "abb_terra_ac", "host": "192.0.2.90", "port": 8080, "unit": 1, "enabled": True, "allow_writes": True}
    assert make_driver(conf) is None
    with pytest.raises(Invalid):
        check_devices([conf])
    db = Database(str(tmp_path / "s.db"))
    db.execute("INSERT INTO settings (key, value) VALUES ('devices', ?)", (json.dumps([conf]),))
    dev = next(d for d in Settings(db, Config()).get("devices") if d["id"] == "wallbox")
    assert dev["host"] == "" and not dev["enabled"] and not dev["allow_writes"]


OIDC = dict(auth_mode="oidc", oidc_client_id="x", secret_key="k" * 32, oidc_discovery_url="https://example.invalid/.well-known/openid-configuration")


def test_login_only_on_public_host(tmp_path):
    with make(tmp_path, auth_open_hosts=frozenset({"helio.lan.example"}), **OIDC) as c:
        lan = {"host": "helio.lan.example"}
        assert c.get("/api/live", headers=lan).status_code == 200
        assert c.get("/api/me", headers=lan).json()["auth"] == "none"
        assert c.get("/api/live", headers={"host": "Helio.Lan.Example:443"}).status_code == 200
        pub = {"host": "helio.example.org"}
        for path in ("/api/live", "/api/settings", "/api/history/day", "/api/live/stream", "/api/history/export?period=day"):
            assert c.get(path, headers=pub).status_code == 401, path
        assert c.put("/api/settings/tariff", json={}, headers=pub).status_code in (401, 403)
        assert c.get("/api/me", headers=pub).json()["auth"] == "oidc"
        r = c.get("/", headers=pub, follow_redirects=False)
        assert r.status_code in (302, 307) and "/auth/login" in r.headers["location"]
        # anything that is not an explicitly open name needs a login (deny by default)
        for host in ("helio.lan.example.evil.net", "203.0.113.25", "", "helio.lan.example@evil"):
            assert c.get("/api/live", headers={"host": host}).status_code == 401, host


def test_public_marker_and_hardening(tmp_path):
    with make(tmp_path, auth_open_hosts=frozenset({"helio.lan.example"}), **OIDC) as c:
        # the public router's marker wins over a forged LAN Host
        forged = {"host": "helio.lan.example", "x-helio-public": "1"}
        assert c.get("/api/live", headers=forged).status_code == 401
        pub = {"host": "helio.example.org"}
        assert c.get("/health", headers=pub).json().keys() == {"status"}
        assert "version" in c.get("/health", headers={"host": "helio.lan.example"}).json()
        for path in ("/healthz", "/iconx", "/auth/x"):
            assert c.get(path, headers=pub, follow_redirects=False).status_code in (302, 307), path
        # GET only reaches the web app (index.html), it signs nobody out
        assert c.get("/auth/logout", headers=pub, follow_redirects=False).status_code != 303
        assert c.post("/auth/logout", headers=pub, follow_redirects=False).status_code == 303


def test_session_needs_sub_and_fresh_sign_in():
    from types import SimpleNamespace
    from helio.auth import session_user
    cfg = Config(session_max_age=3600)
    now = int(__import__("time").time())
    ok = SimpleNamespace(session={"user": {"sub": "a"}, "iat": now})
    assert session_user(ok, cfg) == {"sub": "a"}
    for session in ({"user": {"sub": None}, "iat": now}, {"user": {"sub": "a"}}, {"user": {"sub": "a"}, "iat": now - 7200}):
        assert session_user(SimpleNamespace(session=dict(session)), cfg) is None


def test_marker_header_empty_value_and_logout_origin(tmp_path):
    with make(tmp_path, auth_open_hosts=frozenset({"helio.lan.example"}), **OIDC) as c:
        assert c.get("/api/live", headers={"host": "helio.lan.example", "x-helio-public": ""}).status_code == 401
        pub = {"host": "helio.example.org"}
        assert c.post("/auth/logout", headers={**pub, "origin": "https://evil.example.org"}).status_code == 403
        assert c.post("/auth/logout", headers={**pub, "origin": "https://helio.example.org"}, follow_redirects=False).status_code == 303


def test_oidc_needs_long_secret(tmp_path):
    import pytest
    with pytest.raises(RuntimeError):
        create_app(Config(data_dir=str(tmp_path), fetch_prices=False, **{**OIDC, "secret_key": "short"}), start_engine=False)


def test_callback_group_sub_and_next(tmp_path, monkeypatch):
    from authlib.integrations.starlette_client import StarletteOAuth2App
    claims = {}

    async def fake_token(self, request, **kw):
        return {"userinfo": claims}

    monkeypatch.setattr(StarletteOAuth2App, "authorize_access_token", fake_token)
    pub = {"host": "helio.example.org"}
    cfg = Config(data_dir=str(tmp_path), simulation=True, fetch_prices=False, oidc_allowed_group="helio-users", **OIDC)
    with TestClient(create_app(cfg, start_engine=False), base_url="https://testserver") as c:
        for bad in ({"sub": "a", "groups": ["other"]}, {"sub": "a", "groups": "helio-users-x"}, {"groups": ["helio-users"]}):
            claims.clear(); claims.update(bad)
            assert c.get("/auth/callback", headers=pub, follow_redirects=False).status_code == 403, bad
        assert c.get("/api/live", headers=pub).status_code == 401
        c.get("/#/laden", headers=pub, follow_redirects=False)
        c.get("/verlauf", headers=pub, follow_redirects=False)  # stores next=/verlauf
        claims.clear(); claims.update({"sub": "a", "name": "T", "groups": ["helio-users"]})
        r = c.get("/auth/callback", headers=pub, follow_redirects=False)
        assert r.status_code in (302, 307) and r.headers["location"] == "/verlauf"
        assert c.get("/api/live", headers=pub).status_code == 200
        assert c.get("/api/me", headers=pub).json()["user"]["name"] == "T"


def test_analysis_series_rejects_far_dates_and_geocode_needs_helio_header(tmp_path):
    from helio.config import Config
    cfg = Config(data_dir=str(tmp_path), fetch_prices=False, fetch_weather=False)
    with TestClient(create_app(cfg, start_engine=False)) as c:
        assert c.get("/api/analysis/series?device=a&channels=x&start=9999-12-31&days=31", headers={"X-Helio": "1"}).status_code == 400
        assert c.get("/api/geocode?q=Musterstadt").status_code == 403


def test_analysis_rejects_odd_month_keys(tmp_path):
    with make(tmp_path) as c:
        for key in ("0999-01", "1-01", "2026-13"):
            assert c.get(f"/api/analysis/consumption?period=month&key={key}").status_code == 400
        assert c.get("/api/analysis/consumption?period=month&key=2026-06").status_code == 200


def test_weekly_report_now_without_channel(tmp_path):
    with make(tmp_path) as c:
        assert c.post("/api/notify/weekly").status_code == 400
