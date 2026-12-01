"""Sign-in through authentik (OIDC). With AUTH_MODE=none the app runs without login. With
AUTH_MODE=oidc and OIDC_* set, every page, API call and live stream needs a session on every
host except the names in AUTH_OPEN_HOSTS (the LAN names): deny by default, so a public
domain is always protected. A request that carries the public marker header (AUTH_PUBLIC_HEADER,
set by the public router) always needs a session, whatever Host it names, so a forged LAN Host
cannot open the public path. Only members of OIDC_ALLOWED_GROUP may sign in (required).
Redirect URI to register: https://<public host>/auth/callback"""

from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from .config import Config

log = logging.getLogger(__name__)

# reachable without a session: exact paths plus two folders (no loose prefix match)
PUBLIC_PATHS = frozenset({"/health", "/livez", "/readyz", "/manifest.webmanifest", "/icon.svg", "/favicon.ico", "/auth/login", "/auth/callback", "/auth/logout", "/api/me"})
PUBLIC_DIRS = ("/assets/",)


def build_router(config: Config) -> APIRouter:
    router = APIRouter()
    oauth = None
    if config.oidc_enabled:
        from authlib.integrations.starlette_client import OAuth

        oauth = OAuth()
        oauth.register(
            "authentik",
            client_id=config.oidc_client_id,
            client_secret=config.oidc_client_secret,
            server_metadata_url=config.oidc_discovery_url,
            client_kwargs={"scope": "openid email profile"},
        )

    @router.get("/auth/login")
    async def login(request: Request):
        if oauth is None:
            return RedirectResponse("/")
        redirect_uri = str(request.url_for("auth_callback"))
        return await oauth.authentik.authorize_redirect(request, redirect_uri)

    @router.get("/auth/callback", name="auth_callback")
    async def callback(request: Request):
        if oauth is None:
            return RedirectResponse("/")
        from authlib.integrations.base_client import OAuthError

        try:
            token = await oauth.authentik.authorize_access_token(request)
        except OAuthError as exc:
            # denied consent, state mismatch, replayed code
            log.info("Anmeldung abgebrochen: %s", exc.error)
            return HTMLResponse('<p>Anmeldung fehlgeschlagen. <a href="/auth/login">Erneut versuchen</a></p>', status_code=403)
        info: dict[str, Any] = token.get("userinfo") or {}
        groups = info.get("groups")
        if not info.get("sub"):
            return JSONResponse({"detail": "Anmeldung ohne Benutzerkennung abgelehnt"}, status_code=403)
        if not config.oidc_allowed_group or not isinstance(groups, list) or config.oidc_allowed_group not in groups:
            # no group configured = nobody: every authentik account must not get in
            return JSONResponse({"detail": "Kein Zugriff für dieses Konto"}, status_code=403)
        target = request.session.get("next", "/")
        request.session.clear()
        request.session["iat"] = int(time.time())
        request.session["user"] = {
            "sub": info.get("sub"),
            "name": info.get("name") or info.get("preferred_username") or info.get("email"),
            "email": info.get("email"),
        }
        if not isinstance(target, str) or not target.startswith("/") or target.startswith("//") or "\\" in target:
            target = "/"
        return RedirectResponse(target)

    @router.post("/auth/logout")
    async def logout(request: Request):
        # POST only, and only from this origin: a link or form on another site (sibling
        # subdomains count as same-site for cookies) cannot sign the user out
        origin = request.headers.get("origin")
        if origin is not None and origin.split("://", 1)[-1].lower() != (request.headers.get("host") or "").lower():
            return JSONResponse({"detail": "Abmelden nur aus der App"}, status_code=403)
        request.session.clear()
        return RedirectResponse("/", status_code=303)

    @router.get("/api/me")
    async def me(request: Request):
        if not login_required(request, config):
            return {"auth": "none", "user": None}
        return {"auth": "oidc", "user": session_user(request, config), "provider": config.oidc_provider_name}

    return router


def request_host(request: Request) -> str:
    """Host the browser asked for, lower case, without port. Traefik passes it through."""
    host = (request.headers.get("host") or "").strip().lower()
    if host.startswith("["):
        return host.split("]")[0] + "]"
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def login_required(request: Request, config: Config) -> bool:
    """Login is needed on every host except the explicitly open LAN names (deny by default),
    and always when the public router marked the request."""
    if not config.oidc_enabled:
        return False
    if config.auth_public_header and config.auth_public_header in request.headers:
        return True
    return request_host(request) not in config.auth_open_hosts


def session_user(request: Request, config: Config) -> dict[str, Any] | None:
    """The signed-in user, or None. The cookie is renewed on every response, so its own
    expiry slides; this enforces an absolute lifetime from the sign-in."""
    user = request.session.get("user")
    iat = request.session.get("iat")
    if not user or not user.get("sub") or not isinstance(iat, int):
        return None
    if time.time() - iat > config.session_max_age:
        request.session.clear()
        return None
    return user


def session_expires_at(request: Request, config: Config) -> float | None:
    iat = request.session.get("iat")
    return iat + config.session_max_age if isinstance(iat, int) else None


class AuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, config: Config):
        super().__init__(app)
        self.config = config

    async def dispatch(self, request: Request, call_next):
        if not login_required(request, self.config):
            return await call_next(request)
        path = request.url.path
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_DIRS) or session_user(request, self.config):
            return await call_next(request)
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Anmeldung erforderlich"}, status_code=401)
        request.session["next"] = path
        return RedirectResponse("/auth/login")
