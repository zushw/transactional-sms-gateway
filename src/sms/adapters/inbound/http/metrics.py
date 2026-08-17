"""Pure-ASGI middleware that measures every HTTP request.

It emits one structured event per request; ``config/metrics.py`` turns that event into the
request count and the duration measurement. Raw ASGI rather than BaseHTTPMiddleware, for the
same reason as RequestIdMiddleware, and installed *inside* it so the event still carries the
request_id — which is what makes a slow request findable afterwards.

The dimension is the route **template**, never the request path. Two reasons, both hard:
``DELETE /v1/consents/{phone}`` carries the recipient's number in its path, and the path of an
unmatched request is caller-controlled — either one would write PII into a metric dimension and
let a caller mint unbounded billable CloudWatch series.

design.md claims acceptance completes in under 200ms at p95. Until now nothing measured it.
"""

from __future__ import annotations

import time
from collections.abc import Callable

import structlog
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_logger = structlog.get_logger(__name__)

REQUEST_EVENT = "http_request_completed"
UNMATCHED_ROUTE = "unmatched"

# Liveness and readiness are orchestrator chatter, not caller traffic: a probe every ten seconds
# is ~8.6k requests a day per replica, which would dominate the latency series it is not part of
# and multiply the API's log volume for no diagnostic gain. Whether the processes are alive is a
# separate signal (roadmap P5), not something this measurement should be asked to carry.
UNMEASURED_ROUTES = frozenset({"/health", "/ready"})

_MILLISECONDS_PER_SECOND = 1000.0
# No response start reached us, so the request produced no status of its own.
_NO_RESPONSE_STATUS = 500


class MetricsMiddleware:
    def __init__(self, app: ASGIApp, clock: Callable[[], float] = time.perf_counter) -> None:
        self._app = app
        # Monotonic by default and injectable so a test can pin the reported duration exactly.
        self._clock = clock

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        started = self._clock()
        status = _NO_RESPONSE_STATUS

        async def send_with_capture(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            await send(message)

        try:
            await self._app(scope, receive, send_with_capture)
        finally:
            # In a finally block so a request that raised past the error handlers is still
            # measured — an endpoint that only ever explodes would otherwise be invisible here.
            elapsed_ms = (self._clock() - started) * _MILLISECONDS_PER_SECOND
            route = _route_template(scope)
            if route not in UNMEASURED_ROUTES:
                _logger.info(
                    REQUEST_EVENT,
                    method=scope.get("method", ""),
                    route=route,
                    # A string because EMF resolves a dimension by reading a top-level member
                    # and requires it to be one; emitting it as a string keeps the log line and
                    # the dimension identical instead of leaving the processor to coerce it.
                    status=str(status),
                    duration_ms=round(elapsed_ms, 2),
                )


def _route_template(scope: Scope) -> str:
    """The matched route's template, or ``unmatched``.

    Starlette puts the matched route in the scope, so this is only available after the inner
    app has run. An unmatched request has none, and its raw path must not be substituted: see
    the module docstring.
    """
    path = getattr(scope.get("route"), "path", None)
    return path if isinstance(path, str) else UNMATCHED_ROUTE
