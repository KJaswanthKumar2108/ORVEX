from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request
from sqlalchemy import text

from app.db.dependencies import try_get_db_session

router = APIRouter()


@router.get("/health")
@router.get("/api/health")
def health(request: Request, details: bool = Query(default=False)) -> dict[str, Any]:
    if not details:
        return {"status": "ok"}

    db_status = "disconnected"
    gen = try_get_db_session(request)
    db = next(gen, None)
    try:
        if db is not None:
            try:
                db.execute(text("SELECT 1"))
                db_status = "connected"
            except Exception:
                db_status = "disconnected"
        else:
            state_status = getattr(request.app.state, "db_status", "not_configured")
            db_status = "not_configured" if state_status == "not_configured" else "disconnected"
    finally:
        gen.close()

    response: dict[str, Any] = {
        "status": "ok" if db_status == "connected" else "degraded",
        "database": db_status,
    }
    gateway = getattr(request.app.state, "mqtt_gateway", None)
    if gateway is not None and hasattr(gateway, "get_status"):
        response["mqtt_gateway"] = gateway.get_status()

    return response
