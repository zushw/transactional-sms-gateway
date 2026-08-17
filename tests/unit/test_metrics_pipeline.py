"""The configured processor chain, end to end: a real log call in, a JSON line out.

Unit tests elsewhere check the EMF envelope in isolation; what needs pinning here is that the
processors are ordered correctly once installed, because the privacy consequence lives in the
order. The EMF processor lifts event values into dimensions, and a dimension is written to the
line in clear — so it has to run before the mask, not after.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
import structlog

from sms.config.logging import configure_logging
from sms.config.metrics import MetricsConfig, MetricSpec
from sms.domain.model.phone import PhoneNumber
from tests.unit.helpers import FixedClock

NUMBER = "+14155552671"
MASKED = "+1******2671"


@pytest.fixture(autouse=True)
def _reset_structlog() -> Iterator[None]:
    yield
    # configure_logging mutates structlog's global configuration; leaving it installed would
    # change how every test that runs later in the session logs.
    structlog.reset_defaults()


def _config(specs: Any = None) -> MetricsConfig:
    kwargs: dict[str, Any] = {
        "namespace": "SmsGatewayTest",
        "provider": "aws",
        "clock": FixedClock().now,
    }
    if specs is not None:
        kwargs["specs"] = specs
    return MetricsConfig(**kwargs)


def _emitted(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    lines = [line for line in capsys.readouterr().out.strip().splitlines() if line.strip()]
    assert len(lines) == 1, lines
    parsed: dict[str, Any] = json.loads(lines[0])
    return parsed


class TestInstalledChain:
    def test_a_mapped_event_carries_the_log_and_the_metric_on_one_line(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        configure_logging("INFO", metrics=_config())
        structlog.get_logger(__name__).error("status_event_unmatched", provider_sid="SM1")

        line = _emitted(capsys)
        assert line["event"] == "status_event_unmatched"
        assert line["provider_sid"] == "SM1"
        assert line["StatusEventsUnmatched"] == 1.0
        assert line["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "SmsGatewayTest"

    def test_the_beat_heartbeat_reaches_the_line_as_a_metric(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        configure_logging("INFO", metrics=_config())
        structlog.get_logger(__name__).info(
            "sweep_completed", failed_for_reconciliation=0, requeued=0
        )

        line = _emitted(capsys)
        assert line["SweepRuns"] == 1.0
        assert line["SweepRequeued"] == 0.0

    def test_without_a_metrics_config_the_chain_adds_no_envelope(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        configure_logging("INFO")
        structlog.get_logger(__name__).error("status_event_unmatched", provider_sid="SM1")

        line = _emitted(capsys)
        assert "_aws" not in line
        assert "StatusEventsUnmatched" not in line

    def test_an_unmapped_event_is_logged_exactly_as_before(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        configure_logging("INFO", metrics=_config())
        structlog.get_logger(__name__).info("consent_granted", phone_number=NUMBER)

        line = _emitted(capsys)
        assert "_aws" not in line
        assert line["phone_number"] == MASKED


class TestMaskingStillApplies:
    def test_a_number_in_a_metric_line_is_masked(self, capsys: pytest.CaptureFixture[str]) -> None:
        configure_logging("INFO", metrics=_config())
        structlog.get_logger(__name__).warning(
            "dispatch_canceled_no_consent", message_id="abc", to=NUMBER
        )

        line = _emitted(capsys)
        assert line["to"] == MASKED
        assert NUMBER not in json.dumps(line)
        assert line["DispatchOutcomes"] == 1.0

    def test_a_value_lifted_into_a_dimension_is_masked_too(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        specs = {"leaky_event": (MetricSpec("Leaky", dimension_fields=("to",)),)}
        configure_logging("INFO", metrics=_config(specs))
        structlog.get_logger(__name__).info("leaky_event", to=NUMBER)

        line = _emitted(capsys)
        assert line["Leaky"] == 1.0
        assert line["to"] == MASKED
        assert NUMBER not in json.dumps(line)

    def test_a_dimension_lifted_from_a_value_object_is_masked(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """This is what the processor order actually buys, and the case that makes it more than
        cosmetic: ``mask_pii`` only rewrites ``str`` values, so a value object in the event
        survives it untouched — while the metrics processor stringifies whatever it lifts into a
        dimension. Ordered before the mask, that new string is masked like any other; ordered
        after, the number would reach the line in clear.

        Reaching this today takes one typo — ``to=message.to`` instead of ``to=message.to.value``.
        """
        specs = {"leaky_event": (MetricSpec("Leaky", dimension_fields=("to",)),)}
        configure_logging("INFO", metrics=_config(specs))
        structlog.get_logger(__name__).info("leaky_event", to=PhoneNumber(NUMBER))

        line = _emitted(capsys)
        assert line["Leaky"] == 1.0
        assert NUMBER not in json.dumps(line)
        assert MASKED in line["to"]
