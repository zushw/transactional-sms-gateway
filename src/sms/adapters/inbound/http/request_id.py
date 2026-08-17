"""Pure-ASGI middleware that assigns a request_id to every request.

Reads ``X-Request-ID`` from the caller (internal services propagate their own) or generates a
UUID; binds it to structlog contextvars so every log line in the request carries it; echoes it
back in the response headers. Implemented as raw ASGI (not BaseHTTPMiddleware) so contextvars
propagate reliably to sync endpoints running in the threadpool.
"""

from __future__ import annotations

import uuid

import structlog
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = b"x-request-id"


class RequestIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        headers = dict(scope["headers"])
        request_id = headers.get(REQUEST_ID_HEADER, b"").decode("latin-1") or str(uuid.uuid4())
        scope.setdefault("state", {})["request_id"] = request_id

        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).append(
                    (REQUEST_ID_HEADER, request_id.encode("latin-1"))
                )
            await send(message)

        try:
            await self._app(scope, receive, send_with_header)
        finally:
            structlog.contextvars.clear_contextvars()
