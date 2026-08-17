"""Liveness and readiness probes. Unauthenticated by design (used by orchestrators)."""

from __future__ import annotations

import structlog
from fastapi import APIRouter, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text

from sms.adapters.inbound.http.deps import Components

_logger = structlog.get_logger(__name__)

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: str


class ReadyResponse(BaseModel):
    status: str
    checks: dict[str, str]


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get(
    "/ready",
    response_model=ReadyResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadyResponse}},
)
def ready(components: Components) -> JSONResponse:
    checks: dict[str, str] = {}

    try:
        with components.engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception:
        _logger.exception("readiness_check_failed", dependency="postgres")
        checks["postgres"] = "unavailable"

    try:
        components.redis.ping()
        checks["redis"] = "ok"
    except Exception:
        _logger.exception("readiness_check_failed", dependency="redis")
        checks["redis"] = "unavailable"

    all_ok = all(state == "ok" for state in checks.values())
    body = ReadyResponse(status="ok" if all_ok else "unavailable", checks=checks)
    return JSONResponse(
        status_code=status.HTTP_200_OK if all_ok else status.HTTP_503_SERVICE_UNAVAILABLE,
        content=body.model_dump(),
    )
