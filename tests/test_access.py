"""Who may do what: without a session nothing but the sign-in answers, no other website can make the
browser of a signed-in user change anything, and with several replicas every change counts."""

import base64
import json
import re
import time

import itsdangerous
import pytest
from fastapi.testclient import TestClient

import helio.app
from helio.app import create_app
from helio.cluster import SoloLeader
from helio.config import Config
from helio.db import open_database

SECRET = "k" * 32
OIDC = dict(auth_mode="oidc", oidc_client_id="x", secret_key=SECRET, oidc_discovery_url="https://example.invalid/.well-known/openid-configuration")
# what a visitor without a session may reach: the sign-in itself, who is signed in, and "is it up"
OPEN = {("GET", "/auth/login"), ("GET", "/auth/callback"), ("POST", "/auth/logout"), ("GET", "/api/me"), ("GET", "/health")}


@pytest.fixture
def client(tmp_path):
    def make(headers=None, **config):
        app = create_app(Config(data_dir=str(tmp_path), simulation=True, fetch_prices=False, fetch_weather=False, **config), start_engine=False)
        return TestClient(app, base_url="https://helio.example.org", headers=headers)

    return make


def operations(app):
    """Every operation of the API, so a new one is checked without touching this file."""
    found = [(method.upper(), re.sub(r"\{\w+\}", "tariff", path)) for path, methods in app.openapi()["paths"].items() for method in methods]
    assert len(found) > 30 and {("PUT", "/api/charging"), ("POST", "/api/system/purge-sim")} <= set(found)
    return found


def contents(app):
    db = app.state.db
    return {t: db.query(f"SELECT * FROM {t} ORDER BY 1") for t in ("settings", "events", "imports", "samples", "daily")}


def cookie(session, secret=SECRET):
    return itsdangerous.TimestampSigner(secret).sign(base64.b64encode(json.dumps(session).encode())).decode()


def test_without_a_session_only_the_sign_in_answers(client):
    with client({"X-Helio": "1"}, **OIDC) as c:
        before = contents(c.app)
        for method, path in operations(c.app):
            if (method, path) in OPEN:
                continue
            answer = c.request(method, path, json={"mode": "now"}, follow_redirects=False)
            assert (answer.status_code, answer.json()) == (401, {"detail": "Anmeldung erforderlich"}), (method, path)
        for path in ("/", "/index.html", "/laden", "/redoc", "/docs/oauth2-redirect"):
            answer = c.get(path, follow_redirects=False)
            assert (answer.status_code, answer.headers["location"]) == (307, "/auth/login"), path
        for path in ("/api/docs", "/api/openapi.json", "/api/unknown", "/api//live"):
            assert c.get(path, follow_redirects=False).status_code == 401, path
        assert contents(c.app) == before


@pytest.mark.parametrize("login", [{}, OIDC], ids=["no login", "login"])
@pytest.mark.parametrize("marker", [None, "0", ""], ids=["missing", "0", "empty"])
def test_another_website_changes_nothing(client, login, marker):
    """The browser sends the session along, but not the marker of the app."""
    headers = {} if marker is None else {"X-Helio": marker}
    with client(headers, **login) as c:
        if login:
            c.cookies.set("helio_session", cookie({"user": {"sub": "a"}, "iat": int(time.time())}))
            assert c.get("/api/live").status_code == 200
        before = contents(c.app)
        changing = [(m, p) for m, p in operations(c.app) if m != "GET" and p.startswith("/api/")]
        assert len(changing) >= 9
        for method, path in changing:
            assert c.request(method, path, json={"mode": "now"}).status_code == 403, (method, path)
        assert contents(c.app) == before


@pytest.mark.parametrize("session, secret, status", [
    ({"user": {"sub": "a"}, "iat": 0}, SECRET, 200),
    ({"user": {"sub": "a"}, "iat": 0}, "z" * 32, 401),
    ({"user": {"sub": "a"}, "iat": -8 * 86400}, SECRET, 401),
    ({"user": {"sub": "a"}, "iat": None}, SECRET, 401),
    ({"user": {"name": "a"}, "iat": 0}, SECRET, 401),
    ({"user": None, "iat": 0}, SECRET, 401),
    ({}, SECRET, 401),
], ids=["valid", "signed by someone else", "signed in a week ago", "without a time", "without an id", "nobody", "empty"])
def test_only_a_fresh_signed_session_counts(client, session, secret, status):
    if isinstance(session.get("iat"), int):
        session = {**session, "iat": int(time.time()) + session["iat"]}
    with client(session_max_age=7 * 86400, **OIDC) as c:
        c.cookies.set("helio_session", cookie(session, secret))
        assert c.get("/api/live").status_code == status


def test_a_changed_cookie_is_worthless(client):
    signed = cookie({"user": None, "iat": int(time.time())})
    forged = base64.b64encode(json.dumps({"user": {"sub": "a"}, "iat": int(time.time())}).encode()).decode() + "." + signed.split(".", 1)[1]
    with client(**OIDC) as c:
        c.cookies.set("helio_session", forged)
        assert c.get("/api/live").status_code == 401


def test_the_web_pages_never_leave_their_folder(client, tmp_path, monkeypatch):
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("the app")
    (static / "icon.svg").write_text("the icon")
    (tmp_path / "secret").write_text("the key")
    (tmp_path / "static-old").mkdir()
    (tmp_path / "static-old" / "secret").write_text("the key")
    monkeypatch.setattr(helio.app, "STATIC_DIR", str(static))
    with client() as c:
        assert c.get("/icon.svg").text == "the icon"
        whole_path = f"{tmp_path}/secret".replace("/", "%2f")
        for path in ("%2e%2e/secret", "..%2fsecret", "assets/..%2f..%2fsecret", "..%2fstatic-old%2fsecret", whole_path):
            assert "key" not in c.get(f"/{path}").text, path


# --- several replicas -------------------------------------------------------------------------
def test_two_quick_changes_on_two_replicas_both_count(client):
    with client({"X-Helio": "1"}) as first, client({"X-Helio": "1"}) as second:
        for c in (first, second):
            c.app.state.settings.background = True  # in a cluster each one looks once a second
            c.app.state.settings.get("charging")
        assert first.put("/api/charging", json={"mode": "now"}).status_code == 200
        assert second.put("/api/charging", json={"car_target_soc": 80}).status_code == 200
        second.app.state.settings.refresh()
        saved = second.app.state.settings.get("charging")
        assert (saved["mode"], saved["car_target_soc"]) == ("now", 80)


def test_the_limits_hold_for_what_two_replicas_save_together(client):
    """Each change is fine for the settings its replica knows, both together are not."""
    with client({"X-Helio": "1"}) as first, client({"X-Helio": "1"}) as second:
        for c in (first, second):
            c.app.state.settings.background = True
            c.app.state.settings.get("charging")
        assert first.put("/api/charging", json={"max_a": 8, "fallback_a": 6}).status_code == 200
        assert second.put("/api/charging", json={"min_a": 10}).status_code == 400
        second.app.state.settings.refresh()
        saved = second.app.state.settings.get("charging")
        assert (saved["min_a"], saved["max_a"]) == (6, 8)


@pytest.mark.parametrize("value, control", [
    (None, False), ("false", False), ("true", True),
    ("", False),
], ids=["missing", "false", "true", "empty"])
def test_with_postgres_the_control_is_off_until_it_is_switched_on(client, monkeypatch, value, control):
    def postgres(path):
        db = open_database(path)
        db.is_postgres = True  # only what decides it: several replicas are possible
        return db

    monkeypatch.setattr(helio.app, "open_database", postgres)
    monkeypatch.setattr(helio.app, "make_leader", lambda db: SoloLeader())
    monkeypatch.delenv("HELIO_CONTROL", raising=False)
    if value is not None:
        monkeypatch.setenv("HELIO_CONTROL", value)
    assert client().app.state.engine.controller.enabled is control
