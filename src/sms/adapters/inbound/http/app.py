"""FastAPI application factory.

Run with ``uvicorn --factory sms.adapters.inbound.http.app:create_app``. Graceful shutdown:
uvicorn stops accepting connections on SIGTERM, in-flight requests finish, then the lifespan
teardown disposes the engine and closes the Redis client.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from sms.adapters.inbound.http.errors import register_error_handlers
from sms.adapters.inbound.http.metrics import MetricsMiddleware
from sms.adapters.inbound.http.request_id import RequestIdMiddleware
from sms.adapters.inbound.http.routers import (
    consents,
    health,
    messages,
    twilio_webhooks,
    verifications,
)
from sms.config.composition import build_components
from sms.config.logging import configure_logging
from sms.config.metrics import metrics_config
from sms.config.settings import Settings, load_settings


def create_app(settings: Settings | None = None) -> FastAPI:
    app_settings = settings if settings is not None else load_settings()
    configure_logging(app_settings.log_level, metrics=metrics_config(app_settings))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        components = build_components(app_settings)
        app.state.components = components
        try:
            yield
        finally:
            components.close()

    app = FastAPI(
        title="SMS Gateway",
        description="Internal transactional SMS gateway. Destination countries are "
        "configuration (US by default; Brazil available as one-way sending).",
        version="0.1.0",
        lifespan=lifespan,
    )
    # Order matters and reads backwards: add_middleware wraps what is already there, so the
    # last one added is the outermost. RequestIdMiddleware has to be outside the metrics
    # middleware — it binds request_id on the way in and clears it on the way out, and the
    # request-completed event is emitted while that binding still exists.
    app.add_middleware(MetricsMiddleware)
    app.add_middleware(RequestIdMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(messages.router)
    app.include_router(consents.router)
    app.include_router(verifications.router)
    app.include_router(twilio_webhooks.router)
    return app
