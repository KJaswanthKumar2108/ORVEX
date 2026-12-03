from __future__ import annotations

import logging
import os
import time
from pathlib import Path

from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import DatabaseConfigurationError, redact_sensitive_text
from app.db.base import Base

logger = logging.getLogger(__name__)

SUPPORTED_POSTGRES_DRIVERS = {"postgresql+psycopg", "postgresql", "postgres"}
REQUIRED_CORE_TABLES = {
    "sites",
    "machines",
    "sensors",
    "telemetry",
    "alerts",
    "energy_wastage_events",
    "machine_health_warnings",
}


def normalize_database_url(database_url: str) -> URL:
    """Normalizes standard PostgreSQL URLs to use the Psycopg 3 driver."""
    cleaned = (database_url or "").strip()
    if not cleaned:
        raise DatabaseConfigurationError("DATABASE_URL must be set before creating the database engine.")

    try:
        url = make_url(cleaned)
    except Exception as exc:
        raise DatabaseConfigurationError("DATABASE_URL is malformed and cannot be parsed.") from exc

    if url.drivername not in SUPPORTED_POSTGRES_DRIVERS:
        raise ValueError(
            f"Unsupported driver '{url.drivername}'. DATABASE_URL must use PostgreSQL "
            "(postgresql+psycopg, postgresql, or postgres)."
        )

    if url.drivername != "postgresql+psycopg":
        url = url.set(drivername="postgresql+psycopg")
    return url


def create_database_engine(database_url: str | None = None) -> Engine:
    """Creates a resilient SQLAlchemy Engine configured for UTC PostgreSQL/TimescaleDB."""
    configured_url = database_url or os.environ.get("DATABASE_URL")
    if not configured_url:
        raise RuntimeError("DATABASE_URL must be set before creating the database engine")

    url = normalize_database_url(configured_url)
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=1800,
        connect_args={"options": "-c timezone=UTC", "connect_timeout": 5},
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Creates a SQLAlchemy session factory bound to the provided engine."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def verify_database_connection(engine: Engine) -> float:
    """Executes SELECT 1 against the database and returns round-trip latency in milliseconds."""
    t0 = time.perf_counter()
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return round((time.perf_counter() - t0) * 1000.0, 2)


def ensure_schema_initialized(engine: Engine) -> None:
    """Ensures ORVEX tables exist, applying Alembic migrations when available or SQLAlchemy DDL fallback."""
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())

    # If core schema already exists and alembic_version is tracked, apply any pending upgrades safely.
    alembic_ini = Path(__file__).resolve().parents[3] / "database" / "alembic.ini"
    if "alembic_version" in existing_tables and alembic_ini.is_file():
        _run_alembic_upgrade(alembic_ini, engine)
        return

    if REQUIRED_CORE_TABLES.issubset(existing_tables):
        _ensure_alert_triage_columns(inspector, engine)
        return

    # Fresh database: prefer Alembic migrations if TimescaleDB extension is available.
    if not existing_tables and alembic_ini.is_file():
        try:
            with engine.connect() as conn:
                has_timescaledb = conn.execute(
                    text("SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb'")
                ).scalar()
            if has_timescaledb:
                _run_alembic_upgrade(alembic_ini, engine)
                return
        except Exception as err:
            logger.warning(
                "Alembic/TimescaleDB check deferred to SQLAlchemy metadata initialization: %s",
                redact_sensitive_text(str(err)),
            )

    import app.db.models  # noqa: F401

    Base.metadata.create_all(bind=engine, checkfirst=True)


def _ensure_alert_triage_columns(inspector, engine: Engine) -> None:
    """Safely adds non-destructive alert triage columns on databases initialized outside Alembic."""
    try:
        cols = {c["name"] for c in inspector.get_columns("alerts")}
    except Exception:
        return
    ddl_statements = []
    if "assigned_to" not in cols:
        ddl_statements.append("ALTER TABLE alerts ADD COLUMN IF NOT EXISTS assigned_to VARCHAR(128)")
    if "acknowledged_at" not in cols:
        ddl_statements.append("ALTER TABLE alerts ADD COLUMN IF NOT EXISTS acknowledged_at TIMESTAMPTZ")
    if "acknowledged_by" not in cols:
        ddl_statements.append("ALTER TABLE alerts ADD COLUMN IF NOT EXISTS acknowledged_by VARCHAR(128)")
    if "triage_notes" not in cols:
        ddl_statements.append("ALTER TABLE alerts ADD COLUMN IF NOT EXISTS triage_notes TEXT")
    if "resolution_notes" not in cols:
        ddl_statements.append("ALTER TABLE alerts ADD COLUMN IF NOT EXISTS resolution_notes TEXT")
    if ddl_statements:
        with engine.begin() as conn:
            for stmt in ddl_statements:
                conn.execute(text(stmt))


def _run_alembic_upgrade(alembic_ini: Path, engine: Engine) -> None:
    """Runs Alembic migrations up to head using the engine's configured URL."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(alembic_ini))
    cfg.set_main_option("sqlalchemy.url", engine.url.render_as_string(hide_password=False).replace("%", "%%"))
    command.upgrade(cfg, "head")
