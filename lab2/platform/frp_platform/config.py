"""Configuration from environment variables only. Secrets are never printed."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


class ConfigError(RuntimeError):
    pass


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        # Name only: the message must not contain values of other variables.
        raise ConfigError(f"missing required environment variable {name}")
    return value


@dataclass(frozen=True)
class Settings:
    service_name: str
    port: int
    jwks_url: str
    jwt_issuer: str
    user_audience: str = "frp-api"
    internal_audience: str = "frp-internal"
    database_url: str | None = None
    on_behalf_allowed_callers: frozenset[str] = field(default_factory=frozenset)
    db_pool_max: int = 5
    db_timeout_s: float = 2.0
    db_query_timeout_s: float = 3.0
    jwks_refresh_cooldown_s: float = 5.0
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, *, needs_database: bool) -> "Settings":
        callers = os.environ.get("ON_BEHALF_ALLOWED_CALLERS", "")
        return cls(
            service_name=_required("SERVICE_NAME"),
            port=int(os.environ.get("PORT", "8000")),
            jwks_url=_required("JWKS_URL"),
            jwt_issuer=_required("JWT_ISSUER"),
            user_audience=os.environ.get("JWT_USER_AUDIENCE", "frp-api"),
            internal_audience=os.environ.get("JWT_INTERNAL_AUDIENCE", "frp-internal"),
            database_url=_required("DATABASE_URL") if needs_database else None,
            on_behalf_allowed_callers=frozenset(c.strip() for c in callers.split(",") if c.strip()),
            db_pool_max=int(os.environ.get("DB_POOL_MAX", "5")),
            db_timeout_s=float(os.environ.get("DB_TIMEOUT_S", "2")),
            db_query_timeout_s=float(os.environ.get("DB_QUERY_TIMEOUT_S", "3")),
            jwks_refresh_cooldown_s=float(os.environ.get("JWKS_REFRESH_COOLDOWN_S", "5")),
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        )
