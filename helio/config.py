"""Start-up configuration from the environment.

Everything a person may want to change at run time (device addresses, tariffs, charging
mode, notifications) lives in the settings table instead (see settings.py); the environment
only holds what the container needs before the database is open, plus secrets. Each secret
(SECRET_KEY, OIDC_CLIENT_SECRET, SMTP_PASSWORD) may also come as a file via <NAME>_FILE, see
secret_files.py.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from .secret_files import secret

# The app was called Sonnenwerk until 28.11.2026: old SONNENWERK_* variables keep working.
for _key, _value in list(os.environ.items()):
    if _key.startswith("SONNENWERK_"):
        os.environ.setdefault("HELIO_" + _key[len("SONNENWERK_"):], _value)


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
    data_dir: str = field(default_factory=lambda: os.environ.get("HELIO_DATA_DIR", "./data"))
    timezone: str = field(default_factory=lambda: os.environ.get("TZ", "Europe/Berlin") or "Europe/Berlin")
    # simulation: the device addresses default to the bundled simulator and the rows written
    # are tagged source='sim', so they can be purged once the real devices are connected
    simulation: bool = field(default_factory=lambda: _bool("HELIO_SIMULATION", False))
    simulator_host: str = field(default_factory=lambda: os.environ.get("HELIO_SIMULATOR_HOST", "127.0.0.1"))
    simulator_port: int = field(default_factory=lambda: int(os.environ.get("HELIO_SIMULATOR_PORT", "1502") or 1502))
    # seed this many days of simulated history into an empty database (simulation only)
    sim_seed_days: int = field(default_factory=lambda: _int("HELIO_SIM_SEED_DAYS", 0))
    poll_interval: float = field(default_factory=lambda: min(30.0, max(1.0, float(os.environ.get("HELIO_POLL_INTERVAL", "5") or 5))))
    secret_key: str = field(default_factory=lambda: secret("SECRET_KEY"))
    trust_proxy_headers: bool = field(default_factory=lambda: _bool("TRUST_PROXY_HEADERS", False))
    # auth: "none" (local, default) or "oidc" (authentik)
    auth_mode: str = field(default_factory=lambda: (os.environ.get("AUTH_MODE", "none") or "none").lower())
    oidc_client_id: str = field(default_factory=lambda: os.environ.get("OIDC_CLIENT_ID", ""))
    oidc_client_secret: str = field(default_factory=lambda: secret("OIDC_CLIENT_SECRET"))
    oidc_discovery_url: str = field(default_factory=lambda: os.environ.get("OIDC_DISCOVERY_URL", ""))
    oidc_provider_name: str = field(default_factory=lambda: os.environ.get("OIDC_PROVIDER_NAME", "authentik"))
    # hosts that stay open without login (LAN names); every other host needs a session
    auth_open_hosts: frozenset = field(default_factory=lambda: frozenset(
        h.strip().lower() for h in os.environ.get("AUTH_OPEN_HOSTS", "").split(",") if h.strip()))
    # header the public router adds (e.g. X-Helio-Public: 1); its presence always needs a login
    auth_public_header: str = field(default_factory=lambda: os.environ.get("AUTH_PUBLIC_HEADER", "X-Helio-Public").strip())
    # absolute session lifetime from sign-in
    session_max_age: int = field(default_factory=lambda: _int("SESSION_MAX_AGE_S", 12 * 3600))
    # only members of this group may sign in (groups claim); empty = nobody may sign in
    oidc_allowed_group: str = field(default_factory=lambda: os.environ.get("OIDC_ALLOWED_GROUP", ""))
    # HELIO_NOTIFY=false: no notifications at all (a second instance running in parallel to the
    # one that reports, e.g. the cluster before the switch); the test button still sends
    notify: bool = field(default_factory=lambda: _bool("HELIO_NOTIFY", True))
    smtp_host: str = field(default_factory=lambda: os.environ.get("SMTP_HOST", ""))
    smtp_port: int = field(default_factory=lambda: _int("SMTP_PORT", 25))
    smtp_username: str = field(default_factory=lambda: os.environ.get("SMTP_USERNAME", ""))
    smtp_password: str = field(default_factory=lambda: secret("SMTP_PASSWORD"))
    smtp_starttls: bool = field(default_factory=lambda: _bool("SMTP_STARTTLS", False))
    smtp_from: str = field(default_factory=lambda: os.environ.get("SMTP_FROM", "helio@localhost"))
    public_url: str = field(default_factory=lambda: os.environ.get("HELIO_PUBLIC_URL", ""))
    price_api_url: str = field(default_factory=lambda: os.environ.get("HELIO_PRICE_API", "https://api.energy-charts.info/v2/price"))
    fetch_prices: bool = field(default_factory=lambda: _bool("HELIO_FETCH_PRICES", True))
    # forecast (Open-Meteo) and expected yield (PVGIS); both free and without an account
    fetch_weather: bool = field(default_factory=lambda: _bool("HELIO_FETCH_WEATHER", True))
    # the charging controller and every Modbus write; off = read-only monitoring
    control_enabled: bool = field(default_factory=lambda: _bool("HELIO_CONTROL", True))

    @property
    def db_path(self) -> str:
        path = os.path.join(self.data_dir, "helio.db")
        legacy = os.path.join(self.data_dir, "sonnenwerk.db")
        # database of the Sonnenwerk era: move it (with its WAL files) before the first connection
        if not os.path.exists(path) and os.path.exists(legacy):
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(legacy + suffix):
                    os.replace(legacy + suffix, path + suffix)
        return path

    @property
    def oidc_enabled(self) -> bool:
        return self.auth_mode == "oidc" and bool(self.oidc_client_id and self.oidc_discovery_url)


def load() -> Config:
    return Config()
