"""HTTP request measurement.

Lives under tests/unit rather than tests/integration deliberately: it needs no Postgres, no
Redis and no Docker. It also uses no mocks — the app under test is a real FastAPI router, which
is the only thing that can prove the route *template* is what ends up in the dimension, since
the template only exists once Starlette has matched the request.
"""

from __future__ import annotations

import json
from collections.abc import Callable, MutableMapping, Sequence
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from structlog.testing import capture_logs

from sms.adapters.inbound.http.metrics import (
    REQUEST_EVENT,
    UNMATCHED_ROUTE,
    MetricsMiddleware,
)
from sms.config.metrics import METRIC_SPECS

NUMBER = "+14155552671"


class _StepClock:
    """Two readings a fixed distance apart, so the reported duration is exact."""

    def __init__(self, step_seconds: float) -> None:
        self._readings = [0.0, step_seconds]

    def __call__(self) -> float:
        return self._readings.pop(0) if self._readings else 0.0


def _app(clock: Callable[[], float] | None = None) -> FastAPI:
    app = FastAPI()

    @app.get("/v1/messages/{message_id}")
    def get_message(message_id: str) -> dict[str, str]:
        return {"id": message_id}

    @app.delete("/v1/consents/{phone}", status_code=204)
    def revoke(phone: str) -> None:
        return None

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("endpoint exploded")

    if clock is None:
        app.add_middleware(MetricsMiddleware)
    else:
        app.add_middleware(MetricsMiddleware, clock=clock)
    return app


def _events(logs: Sequence[MutableMapping[str, Any]]) -> list[MutableMapping[str, Any]]:
    return [entry for entry in logs if entry["event"] == REQUEST_EVENT]


class TestRouteTemplate:
    def test_the_dimension_is_the_template_not_the_path(self) -> None:
        """The opt-out route carries the recipient's number in its path. A raw path as a
        dimension would write PII into a metric and give every recipient their own billable
        series."""
        with capture_logs() as logs, TestClient(_app()) as client:
            assert client.delete(f"/v1/consents/{NUMBER}").status_code == 204

        event = _events(logs)[0]
        assert event["route"] == "/v1/consents/{phone}"
        assert "14155552671" not in json.dumps(event)

    def test_an_unmatched_path_is_never_used_as_a_dimension(self) -> None:
        """An unrouted path is caller-controlled: substituting it would let a caller mint
        unbounded series, and a typo on the opt-out route would carry a number into one."""
        with capture_logs() as logs, TestClient(_app()) as client:
            assert client.get(f"/v1/consent/{NUMBER}").status_code == 404

        event = _events(logs)[0]
        assert event["route"] == UNMATCHED_ROUTE
        assert "14155552671" not in json.dumps(event)

    def test_a_path_parameter_does_not_fragment_the_series(self) -> None:
        with capture_logs() as logs, TestClient(_app()) as client:
            client.get("/v1/messages/abc")
            client.get("/v1/messages/def")

        assert [event["route"] for event in _events(logs)] == [
            "/v1/messages/{message_id}",
            "/v1/messages/{message_id}",
        ]


class TestMeasurement:
    def test_the_status_is_captured_as_a_string(self) -> None:
        with capture_logs() as logs, TestClient(_app()) as client:
            client.get("/v1/messages/abc")

        assert _events(logs)[0]["status"] == "200"

    def test_the_duration_is_reported_in_milliseconds(self) -> None:
        with capture_logs() as logs, TestClient(_app(clock=_StepClock(0.25))) as client:
            client.get("/v1/messages/abc")

        assert _events(logs)[0]["duration_ms"] == 250.0

    def test_the_method_is_recorded(self) -> None:
        with capture_logs() as logs, TestClient(_app()) as client:
            client.delete(f"/v1/consents/{NUMBER}")

        assert _events(logs)[0]["method"] == "DELETE"

    def test_a_request_that_raises_is_still_measured(self) -> None:
        """An endpoint that only ever explodes would otherwise be invisible in the metric."""
        client = TestClient(_app(), raise_server_exceptions=False)
        with capture_logs() as logs, client:
            assert client.get("/boom").status_code == 500

        event = _events(logs)[0]
        assert event["route"] == "/boom"
        assert event["status"] == "500"


class TestExclusions:
    def test_probes_are_not_measured(self) -> None:
        """A probe every ten seconds is ~8.6k requests a day per replica: it would dominate the
        latency series it is not part of. Process liveness is a separate signal (P5)."""
        with capture_logs() as logs, TestClient(_app()) as client:
            assert client.get("/health").status_code == 200

        assert _events(logs) == []

    def test_a_non_http_scope_passes_straight_through(self) -> None:
        # TestClient's context manager runs the lifespan, which is a non-http scope; reaching
        # the request below at all proves it was forwarded rather than measured.
        with capture_logs() as logs, TestClient(_app()) as client:
            client.get("/v1/messages/abc")

        assert len(_events(logs)) == 1


def test_the_emitted_event_is_the_one_the_metric_table_maps() -> None:
    """The single failure mode of a derived table: rename the event on one side only and the
    metric disappears silently."""
    assert REQUEST_EVENT in METRIC_SPECS


@pytest.mark.parametrize("metric", ["HttpRequests", "HttpRequestDuration"])
def test_the_http_metrics_are_declared(metric: str) -> None:
    assert metric in {spec.name for spec in METRIC_SPECS[REQUEST_EVENT]}
