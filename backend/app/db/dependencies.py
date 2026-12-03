from __future__ import annotations

import logging
import threading
from collections.abc import Generator

from fastapi import FastAPI, HTTPException, Request
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import Session

from app.core.config import (
    DatabaseConfigurationError,
    Settings,
    get_settings,
    redact_sensitive_text,
    redact_url,
    validate_database_configuration,
)
from app.db.session import (
    create_database_engine,
    create_session_factory,
    ensure_schema_initialized,
    verify_database_connection,
)

logger = logging.getLogger(__name__)
_init_lock = threading.Lock()


def initialize_database_state(application: FastAPI, settings: Settings | None = None) -> None:
    """Initializes database engine, verifies connectivity, and ensures schema readiness safely."""
    with _init_lock:
        resolved_settings = settings or get_settings()
        application.state.db_initialized_attempted = True
        application.state.db_engine = getattr(application.state, "db_engine", None)
        application.state.session_factory = None
        application.state.db_configured = False
        application.state.db_schema_initialized = False
        application.state.db_status = "not_configured"
        application.state.db_error = None

        if not resolved_settings.database_url:
            msg = (
                "Database is not configured. Set DATABASE_URL "
                "(e.g. postgresql+psycopg://user:password@host:port/dbname) or POSTGRES_* variables."
            )
            application.state.db_error = msg
            if resolved_settings.environment not in {"test", "testing"}:
                logger.error("ORVEX startup database validation: %s", msg)
            if resolved_settings.strict_db_startup:
                raise DatabaseConfigurationError(msg)
            return

        try:
            validated_url = validate_database_configuration(resolved_settings)
        except (DatabaseConfigurationError, ValueError) as config_err:
            safe_msg = redact_sensitive_text(str(config_err))
            application.state.db_status = "configuration_error"
            application.state.db_error = safe_msg
            logger.error("ORVEX database configuration error: %s", safe_msg)
            if resolved_settings.strict_db_startup:
                raise
            return

        application.state.db_configured = True
        try:
            engine = create_database_engine(validated_url)
        except Exception as err:
            safe_msg = redact_sensitive_text(str(err))
            application.state.db_status = "configuration_error"
            application.state.db_error = f"Failed to create database engine: {safe_msg}"
            logger.error("ORVEX database engine creation failed: %s", safe_msg)
            return

        application.state.db_engine = engine
        application.state.session_factory = create_session_factory(engine)

        try:
            latency_ms = verify_database_connection(engine)
            ensure_schema_initialized(engine)
            application.state.db_status = "connected"
            application.state.db_schema_initialized = True
            application.state.db_error = None
            logger.info(
                "Database connected (%s, ping=%.2f ms).",
                redact_url(validated_url),
                latency_ms,
            )
        except (OperationalError, InterfaceError) as conn_err:
            safe_msg = redact_sensitive_text(str(conn_err).splitlines()[0])
            application.state.db_status = "unavailable"
            application.state.db_error = (
                "Database is unavailable. Verify PostgreSQL/TimescaleDB is running and reachable."
            )
            logger.warning(
                "Database unreachable during startup (%s): %s",
                redact_url(validated_url),
                safe_msg,
            )
        except Exception as err:
            safe_msg = redact_sensitive_text(str(err))
            application.state.db_status = "unavailable"
            application.state.db_error = "Database initialization failed."
            logger.error("Database schema/startup check failed: %s", safe_msg)


def ensure_runtime_database_ready(application: FastAPI) -> None:
    """Lazily initializes or recovers the database connection and schema when needed."""
    if not getattr(application.state, "db_initialized_attempted", False):
        initialize_database_state(application)

    session_factory = getattr(application.state, "session_factory", None)
    engine = getattr(application.state, "db_engine", None)

    if session_factory is None:
        detail = getattr(application.state, "db_error", None) or "Database is not configured."
        raise HTTPException(status_code=503, detail=detail)

    if engine is not None and not getattr(application.state, "db_schema_initialized", False):
        with _init_lock:
            if not getattr(application.state, "db_schema_initialized", False):
                try:
                    verify_database_connection(engine)
                    ensure_schema_initialized(engine)
                    application.state.db_schema_initialized = True
                    application.state.db_status = "connected"
                    application.state.db_error = None
                except (OperationalError, InterfaceError) as conn_err:
                    application.state.db_status = "unavailable"
                    application.state.db_error = (
                        "Database is unavailable. Verify PostgreSQL/TimescaleDB is running and reachable."
                    )
                    logger.warning(
                        "Database connection attempt failed: %s",
                        redact_sensitive_text(str(conn_err).splitlines()[0]),
                    )
                    raise HTTPException(
                        status_code=503,
                        detail=application.state.db_error,
                    ) from conn_err


def get_db_session(request: Request) -> Generator[Session, None, None]:
    """FastAPI dependency providing a managed SQLAlchemy Session with automatic recovery."""
    ensure_runtime_database_ready(request.app)
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        try:
            yield session
            request.app.state.db_status = "connected"
            request.app.state.db_error = None
        except (OperationalError, InterfaceError) as conn_err:
            request.app.state.db_status = "unavailable"
            request.app.state.db_error = (
                "Database is unavailable. Verify PostgreSQL/TimescaleDB is running and reachable."
            )
            logger.warning(
                "Database connection lost during request: %s",
                redact_sensitive_text(str(conn_err).splitlines()[0]),
            )
            raise HTTPException(
                status_code=503,
                detail=request.app.state.db_error,
            ) from conn_err


def try_get_db_session(request: Request) -> Generator[Session | None, None, None]:
    """Non-throwing DB session dependency for observability endpoints that must report DB outages."""
    try:
        ensure_runtime_database_ready(request.app)
    except HTTPException:
        yield None
        return

    session_factory = getattr(request.app.state, "session_factory", None)
    if session_factory is None:
        yield None
        return

    with session_factory() as session:
        yield session
