"""Sign-in through authentik (OIDC). With AUTH_MODE=none the app runs without login. With
AUTH_MODE=oidc and OIDC_* set, every page, API call and live stream needs a session on every
host except the names in AUTH_OPEN_HOSTS (the LAN names): deny by default, so a public
domain is always protected. Redirect URI to register: https://<public host>/auth/callback"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from .config import Config

log = logging.getLogger(__name__)

PUBLIC_PREFIXES = ("/health", "/auth/", "/assets/", "/favicon", "/manifest.webmanifest", "/icon")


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
            client_kwargs={"scope": "openid email profile groups"},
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
        token = await oauth.authentik.authorize_access_token(request)
        info: dict[str, Any] = token.get("userinfo") or {}
        groups = info.get("groups") or []
        if config.oidc_allowed_group and config.oidc_allowed_group not in groups:
            return JSONResponse({"detail": "Kein Zugriff für dieses Konto"}, status_code=403)
        request.session["user"] = {
            "sub": info.get("sub"),
            "name": info.get("name") or info.get("preferred_username") or info.get("email"),
            "email": info.get("email"),
        }
        target = request.session.pop("next", "/")
        if not isinstance(target, str) or not target.startswith("/") or target.startswith("//") or "\\" in target:
            target = "/"
        return RedirectResponse(target)

    @router.get("/auth/logout")
    async def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/")

    @router.get("/api/me")
    async def me(request: Request):
        if not login_required(request, config):
            return {"auth": "none", "user": None}
        return {"auth": "oidc", "user": request.session.get("user"), "provider": config.oidc_provider_name}

    return router


def request_host(request: Request) -> str:
    """Host the browser asked for, lower case, without port. Traefik passes it through."""
    host = (request.headers.get("host") or "").strip().lower()
    if host.startswith("["):
        return host.split("]")[0] + "]"
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def login_required(request: Request, config: Config) -> bool:
    """Login is needed on every host except the explicitly open LAN names (deny by default)."""
    return config.oidc_enabled and request_host(request) not in config.auth_open_hosts


class AuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, config: Config):
        super().__init__(app)
        self.config = config

    async def dispatch(self, request: Request, call_next):
        if not login_required(request, self.config):
            return await call_next(request)
        path = request.url.path
        if path.startswith(PUBLIC_PREFIXES) or path == "/api/me" or request.session.get("user"):
            return await call_next(request)
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Anmeldung erforderlich"}, status_code=401)
        request.session["next"] = path
        return RedirectResponse("/auth/login")
