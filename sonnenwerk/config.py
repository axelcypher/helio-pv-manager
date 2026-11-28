"""Start-up configuration from the environment.

Everything a person may want to change at run time (device addresses, tariffs, charging
mode, notifications) lives in the settings table instead (see settings.py); the environment
only holds what the container needs before the database is open, plus secrets.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "ja"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class Config:
    data_dir: str = field(default_factory=lambda: os.environ.get("SONNENWERK_DATA_DIR", "./data"))
    timezone: str = field(default_factory=lambda: os.environ.get("TZ", "Europe/Berlin") or "Europe/Berlin")
    # simulation: the device addresses default to the bundled simulator and the rows written
    # are tagged source='sim', so they can be purged once the real devices are connected
    simulation: bool = field(default_factory=lambda: _bool("SONNENWERK_SIMULATION", False))
    simulator_host: str = field(default_factory=lambda: os.environ.get("SONNENWERK_SIMULATOR_HOST", "127.0.0.1"))
    simulator_port: int = field(default_factory=lambda: int(os.environ.get("SONNENWERK_SIMULATOR_PORT", "1502") or 1502))
    # seed this many days of simulated history into an empty database (simulation only)
    sim_seed_days: int = field(default_factory=lambda: _int("SONNENWERK_SIM_SEED_DAYS", 0))
    poll_interval: float = field(default_factory=lambda: min(30.0, max(1.0, float(os.environ.get("SONNENWERK_POLL_INTERVAL", "5") or 5))))
    secret_key: str = field(default_factory=lambda: os.environ.get("SECRET_KEY", ""))
    trust_proxy_headers: bool = field(default_factory=lambda: _bool("TRUST_PROXY_HEADERS", False))
    # auth: "none" (local, default) or "oidc" (authentik)
    auth_mode: str = field(default_factory=lambda: (os.environ.get("AUTH_MODE", "none") or "none").lower())
    oidc_client_id: str = field(default_factory=lambda: os.environ.get("OIDC_CLIENT_ID", ""))
    oidc_client_secret: str = field(default_factory=lambda: os.environ.get("OIDC_CLIENT_SECRET", ""))
    oidc_discovery_url: str = field(default_factory=lambda: os.environ.get("OIDC_DISCOVERY_URL", ""))
    oidc_provider_name: str = field(default_factory=lambda: os.environ.get("OIDC_PROVIDER_NAME", "authentik"))
    # optional: only members of this group may sign in (groups claim)
    oidc_allowed_group: str = field(default_factory=lambda: os.environ.get("OIDC_ALLOWED_GROUP", ""))
    smtp_host: str = field(default_factory=lambda: os.environ.get("SMTP_HOST", ""))
    smtp_port: int = field(default_factory=lambda: _int("SMTP_PORT", 25))
    smtp_username: str = field(default_factory=lambda: os.environ.get("SMTP_USERNAME", ""))
    smtp_password: str = field(default_factory=lambda: os.environ.get("SMTP_PASSWORD", ""))
    smtp_starttls: bool = field(default_factory=lambda: _bool("SMTP_STARTTLS", False))
    smtp_from: str = field(default_factory=lambda: os.environ.get("SMTP_FROM", "sonnenwerk@localhost"))
    public_url: str = field(default_factory=lambda: os.environ.get("SONNENWERK_PUBLIC_URL", ""))
    price_api_url: str = field(default_factory=lambda: os.environ.get("SONNENWERK_PRICE_API", "https://api.energy-charts.info/v2/price"))
    fetch_prices: bool = field(default_factory=lambda: _bool("SONNENWERK_FETCH_PRICES", True))
    # the charging controller and every Modbus write; off = read-only monitoring
    control_enabled: bool = field(default_factory=lambda: _bool("SONNENWERK_CONTROL", True))

    @property
    def db_path(self) -> str:
        return os.path.join(self.data_dir, "sonnenwerk.db")

    @property
    def oidc_enabled(self) -> bool:
        return self.auth_mode == "oidc" and bool(self.oidc_client_id and self.oidc_discovery_url)


def load() -> Config:
    return Config()
