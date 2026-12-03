from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[3]


class DatabaseConfigurationError(RuntimeError):
    """Raised when required database configuration is missing or invalid."""


def redact_url(url: str | None) -> str:
    """Masks sensitive credentials in database connection URLs for safe logging."""
    if not url:
        return "not-configured"
    # Matches scheme://user:password@host:port/dbname
    return re.sub(r"://([^:@]+):([^@]+)@", r"://\1:***@", url)


def redact_sensitive_text(message: str) -> str:
    """Redacts credential-bearing URLs from arbitrary error text before logging or returning."""
    return re.sub(r"([a-zA-Z0-9+_-]+://)([^:@/\s]+):([^@\s]+)@", r"\1\2:***@", message)


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str | None
    mqtt_enabled: bool
    mqtt_host: str
    mqtt_port: int
    mqtt_username: str | None
    mqtt_password: str | None
    mqtt_topic_prefix: str
    mqtt_client_id: str
    mqtt_keepalive: int
    mqtt_reconnect_interval_seconds: float
    mqtt_tls_enabled: bool
    mqtt_tls_ca_cert: str | None
    mqtt_max_payload_bytes: int
    # Stage 8B Security & Production fields (with default values for backward-compatibility)
    environment: str = "development"
    cors_origins: tuple[str, ...] = (
        "http://localhost:3000",
        "http://localhost:5173",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
        "http://localhost:8080",
        "http://127.0.0.1:8080",
    )
    max_request_body_bytes: int = 2_097_152  # 2 MB payload protection
    rate_limit_enabled: bool = True
    rate_limit_per_minute: int = 600
    app_version: str = "1.0.0"
    strict_db_startup: bool = False


def _load_env_files() -> None:
    """Loads .env from project root or current working directory without overriding process env."""
    root_env = PROJECT_ROOT / ".env"
    if root_env.is_file():
        load_dotenv(root_env, override=False)
    cwd_env = Path.cwd() / ".env"
    if cwd_env.is_file() and cwd_env.resolve() != root_env.resolve():
        load_dotenv(cwd_env, override=False)


def _resolve_database_url() -> str | None:
    """Resolves DATABASE_URL directly or from POSTGRES_* environment variables."""
    if "DATABASE_URL" in os.environ:
        raw = os.environ.get("DATABASE_URL", "").strip()
        return raw or None

    pg_host = os.environ.get("POSTGRES_HOST", "").strip()
    pg_db = os.environ.get("POSTGRES_DB", "").strip()
    pg_user = os.environ.get("POSTGRES_USER", "").strip()
    pg_password = os.environ.get("POSTGRES_PASSWORD", "").strip()
    pg_port = os.environ.get("POSTGRES_PORT", "5432").strip() or "5432"

    if pg_db and pg_user and pg_password:
        host = pg_host or "localhost"
        return (
            f"postgresql+psycopg://{quote_plus(pg_user)}:{quote_plus(pg_password)}"
            f"@{host}:{pg_port}/{quote_plus(pg_db)}"
        )
    return None


def validate_database_configuration(settings: Settings) -> str:
    """Validates that database configuration is present and uses a supported PostgreSQL scheme."""
    if not settings.database_url:
        raise DatabaseConfigurationError(
            "DATABASE_URL is not configured. Set DATABASE_URL (e.g. "
            "postgresql+psycopg://user:password@host:port/dbname) or POSTGRES_* variables in .env."
        )
    from sqlalchemy.engine import make_url

    try:
        parsed = make_url(settings.database_url)
    except Exception as exc:
        raise DatabaseConfigurationError(
            "DATABASE_URL is malformed and could not be parsed as a PostgreSQL connection URL."
        ) from exc

    if parsed.drivername not in {"postgresql+psycopg", "postgresql", "postgres"}:
        raise DatabaseConfigurationError(
            f"Unsupported database driver '{parsed.drivername}'. "
            "ORVEX requires PostgreSQL/TimescaleDB (postgresql+psycopg, postgresql, or postgres)."
        )
    return settings.database_url


def get_settings() -> Settings:
    _load_env_files()
    database_url = _resolve_database_url()

    mqtt_enabled_str = os.environ.get("MQTT_ENABLED", "true").strip().lower()
    mqtt_enabled = mqtt_enabled_str not in {"false", "0", "no", "off", "disable", "disabled"}

    mqtt_username = os.environ.get("MQTT_USERNAME") or None
    if mqtt_username == "":
        mqtt_username = None

    mqtt_password = os.environ.get("MQTT_PASSWORD") or None
    if mqtt_password == "":
        mqtt_password = None

    mqtt_tls_enabled_str = os.environ.get("MQTT_TLS_ENABLED", "false").strip().lower()
    mqtt_tls_enabled = mqtt_tls_enabled_str in {"true", "1", "yes", "on", "enable", "enabled"}

    environment = os.environ.get("ENVIRONMENT", "development").strip().lower()

    cors_env = os.environ.get("CORS_ORIGINS")
    if cors_env:
        cors_origins = tuple(o.strip() for o in cors_env.split(",") if o.strip())
    elif environment == "production":
        cors_origins = (
            "http://localhost:8080",
            "http://127.0.0.1:8080",
            "http://localhost",
            "http://127.0.0.1",
        )
    else:
        cors_origins = (
            "http://localhost:3000",
            "http://localhost:5173",
            "http://127.0.0.1:3000",
            "http://127.0.0.1:5173",
            "http://localhost:8080",
            "http://127.0.0.1:8080",
        )

    rate_limit_enabled_str = os.environ.get("RATE_LIMIT_ENABLED", "true").strip().lower()
    rate_limit_enabled = rate_limit_enabled_str not in {"false", "0", "no", "off", "disable"}

    strict_db_str = os.environ.get("STRICT_DB_STARTUP", "false").strip().lower()
    strict_db_startup = strict_db_str in {"true", "1", "yes", "on", "enable", "enabled"}

    return Settings(
        database_url=database_url,
        mqtt_enabled=mqtt_enabled,
        mqtt_host=os.environ.get("MQTT_HOST", "localhost"),
        mqtt_port=int(os.environ.get("MQTT_PORT", "1883")),
        mqtt_username=mqtt_username,
        mqtt_password=mqtt_password,
        mqtt_topic_prefix=os.environ.get("MQTT_TOPIC_PREFIX", "orvex").strip("/"),
        mqtt_client_id=os.environ.get("MQTT_CLIENT_ID", "orvex-backend-gateway"),
        mqtt_keepalive=int(os.environ.get("MQTT_KEEPALIVE", "60")),
        mqtt_reconnect_interval_seconds=float(os.environ.get("MQTT_RECONNECT_INTERVAL_SECONDS", "5.0")),
        mqtt_tls_enabled=mqtt_tls_enabled,
        mqtt_tls_ca_cert=os.environ.get("MQTT_TLS_CA_CERT") or None,
        mqtt_max_payload_bytes=int(os.environ.get("MQTT_MAX_PAYLOAD_BYTES", "65536")),
        environment=environment,
        cors_origins=cors_origins,
        max_request_body_bytes=int(os.environ.get("MAX_REQUEST_BODY_BYTES", "2097152")),
        rate_limit_enabled=rate_limit_enabled,
        rate_limit_per_minute=int(os.environ.get("RATE_LIMIT_PER_MINUTE", "600")),
        app_version=os.environ.get("APP_VERSION", "1.0.0"),
        strict_db_startup=strict_db_startup,
    )
