from fastapi.testclient import TestClient

from sonnenwerk.app import create_app
from sonnenwerk.config import Config


def make(tmp_path, **kw):
    cfg = Config(data_dir=str(tmp_path), simulation=True, fetch_prices=False, **kw)
    return TestClient(create_app(cfg, start_engine=False))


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


def test_secrets_are_masked(tmp_path):
    with make(tmp_path) as c:
        c.put("/api/settings/notifications", json={"telegram": {"enabled": True, "token": "geheim", "chat_id": "1"}})
        pub = c.get("/api/settings").json()["settings"]["notifications"]["telegram"]
        assert pub["token"] != "geheim"
        # sending the mask back keeps the stored value
        c.put("/api/settings/notifications", json={"telegram": pub})
        assert c.app.state.settings.get("notifications")["telegram"]["token"] == "geheim"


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
    with make(tmp_path, auth_mode="oidc", oidc_client_id="x", oidc_discovery_url="https://example.invalid/.well-known/openid-configuration") as c:
        assert c.get("/api/live").status_code == 401
        assert c.get("/health").status_code == 200
        r = c.get("/", follow_redirects=False)
        assert r.status_code in (302, 307) and "/auth/login" in r.headers["location"]
