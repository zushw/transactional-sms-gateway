"""EMF emission. CloudWatch ignores a malformed line without complaining, so the shape is
pinned field by field rather than smoke-tested."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sms.application.dispatch_message import DispatchOutcome
from sms.config.metrics import (
    DISPATCH_OUTCOMES_METRIC,
    METRIC_SPECS,
    MetricsConfig,
    MetricSpec,
    add_emf_metrics,
)
from tests.unit.helpers import NOW, FixedClock

# The five alarms of docs/deploy-checklist.md section 6, by the log event each one watches.
CHECKLIST_ALARM_EVENTS = (
    "message_requires_reconciliation",
    "status_event_unmatched",
    "dispatch_failed_permanent",
    "aws_quota_exhausted",
    "sweep_completed",
)


def _config(specs: Mapping[str, tuple[MetricSpec, ...]] | None = None) -> MetricsConfig:
    return MetricsConfig(
        namespace="SmsGatewayTest",
        provider="aws",
        specs=specs if specs is not None else METRIC_SPECS,
        clock=FixedClock().now,
    )


def _emit(event: dict[str, Any], specs: Mapping[str, tuple[MetricSpec, ...]] | None = None) -> Any:
    return add_emf_metrics(_config(specs))(None, "info", event)


def _directives(line: Any) -> list[dict[str, Any]]:
    directives: list[dict[str, Any]] = line["_aws"]["CloudWatchMetrics"]
    return directives


class TestEnvelope:
    def test_an_event_with_no_value_field_counts_one_occurrence(self) -> None:
        line = _emit({"event": "status_event_unmatched", "provider_sid": "SM1"})
        assert line["StatusEventsUnmatched"] == 1.0
        assert _directives(line)[0]["Metrics"] == [
            {"Name": "StatusEventsUnmatched", "Unit": "Count"}
        ]

    def test_the_value_comes_from_the_named_field(self) -> None:
        line = _emit({"event": "held_messages_released", "count": 7})
        assert line["HeldMessagesReleased"] == 7.0

    def test_every_dimension_key_is_a_top_level_string(self) -> None:
        """EMF resolves a dimension by looking up its name as a top-level member. A dimension
        declared but absent, or present as a non-string, makes CloudWatch drop the metric."""
        line = _emit({"event": "dispatch_failed_permanent", "provider_error_code": "21610"})
        for directive in _directives(line):
            for dimension_set in directive["Dimensions"]:
                for key in dimension_set:
                    assert isinstance(line[key], str), key

    def test_every_metric_name_is_a_top_level_number(self) -> None:
        line = _emit({"event": "sweep_completed", "failed_for_reconciliation": 0, "requeued": 3})
        for directive in _directives(line):
            for metric in directive["Metrics"]:
                assert isinstance(line[metric["Name"]], float), metric["Name"]

    def test_the_namespace_is_the_configured_one(self) -> None:
        line = _emit({"event": "aws_quota_exhausted"})
        assert _directives(line)[0]["Namespace"] == "SmsGatewayTest"

    def test_the_timestamp_is_milliseconds_from_the_injected_clock(self) -> None:
        line = _emit({"event": "aws_quota_exhausted"})
        assert line["_aws"]["Timestamp"] == int(NOW.timestamp() * 1000)

    def test_the_original_event_survives_alongside_the_metric(self) -> None:
        """The metric rides on the log line that produced it, so the context that makes it
        diagnosable (request_id, message_id) has to still be there."""
        line = _emit({"event": "message_requires_reconciliation", "message_id": "abc"})
        assert line["event"] == "message_requires_reconciliation"
        assert line["message_id"] == "abc"

    def test_an_unmapped_event_passes_through_untouched(self) -> None:
        event = {"event": "consent_granted", "phone_number": "+1******2671"}
        assert _emit(dict(event)) == event

    def test_an_event_without_a_name_passes_through_untouched(self) -> None:
        assert _emit({"level": "info"}) == {"level": "info"}


class TestMultipleMetricsOnOneEvent:
    def test_one_event_can_carry_two_metrics(self) -> None:
        line = _emit({"event": "sweep_completed", "failed_for_reconciliation": 0, "requeued": 2})
        assert line["SweepRuns"] == 1.0
        assert line["SweepRequeued"] == 2.0

    def test_metrics_sharing_a_dimension_set_share_one_directive(self) -> None:
        line = _emit({"event": "sweep_completed", "failed_for_reconciliation": 0, "requeued": 2})
        assert len(_directives(line)) == 1
        assert {metric["Name"] for metric in _directives(line)[0]["Metrics"]} == {
            "SweepRuns",
            "SweepRequeued",
        }

    def test_different_dimension_sets_produce_separate_directives(self) -> None:
        """Dimensions apply per directive, so two metrics needing different sets cannot share
        one — merging them would silently mis-dimension whichever lost."""
        specs = {
            "http_request_completed": (
                MetricSpec(
                    "HttpRequests",
                    dimension_fields=("route", "status"),
                    include_provider=False,
                ),
                MetricSpec(
                    "HttpRequestDuration",
                    unit="Milliseconds",
                    value_field="duration_ms",
                    dimension_fields=("route",),
                    include_provider=False,
                ),
            )
        }
        line = _emit(
            {
                "event": "http_request_completed",
                "route": "/v1/messages",
                "status": "202",
                "duration_ms": 12.5,
            },
            specs,
        )
        sets = [directive["Dimensions"][0] for directive in _directives(line)]
        assert sorted(sets) == [["route"], ["route", "status"]]
        assert line["HttpRequestDuration"] == 12.5
        assert line["HttpRequests"] == 1.0


class TestDroppedMetrics:
    """A metric that cannot be built correctly is left out; the log line still goes out. The
    alternative — emitting it without its dimension — writes into a different series than the
    one the alarm watches, which is worse than a gap because it looks like data."""

    def test_a_missing_dimension_field_drops_that_metric_only(self) -> None:
        specs = {
            "http_request_completed": (
                MetricSpec("HttpRequests", dimension_fields=("route",), include_provider=False),
                MetricSpec("HttpRequestDuration", value_field="duration_ms"),
            )
        }
        line = _emit({"event": "http_request_completed", "duration_ms": 3.0}, specs)
        assert "HttpRequests" not in line
        assert line["HttpRequestDuration"] == 3.0

    def test_a_non_numeric_value_field_drops_the_metric(self) -> None:
        line = _emit({"event": "held_messages_released", "count": "seven"})
        assert "_aws" not in line

    def test_a_missing_value_field_drops_the_metric(self) -> None:
        line = _emit({"event": "held_messages_released"})
        assert "_aws" not in line

    def test_a_boolean_is_not_counted_as_one(self) -> None:
        """bool is an int subclass: a True read as a measurement would be a number nobody
        meant to report."""
        line = _emit({"event": "held_messages_released", "count": True})
        assert "_aws" not in line

    def test_a_structured_dimension_value_drops_the_metric(self) -> None:
        specs = {
            "http_request_completed": (
                MetricSpec("HttpRequests", dimension_fields=("route",), include_provider=False),
            )
        }
        line = _emit({"event": "http_request_completed", "route": ["/v1", "/messages"]}, specs)
        assert "_aws" not in line


class TestDimensions:
    def test_the_provider_is_a_dimension_on_the_message_path(self) -> None:
        line = _emit({"event": "message_requires_reconciliation"})
        assert line["provider"] == "aws"
        assert _directives(line)[0]["Dimensions"] == [["provider"]]

    def test_the_dispatch_outcome_is_a_dimension_so_the_rate_has_a_denominator(self) -> None:
        """All eight outcomes share one metric name; without the outcome dimension there is no
        total to compute 'failed_permanent rate above normal' against."""
        failed = _emit({"event": "dispatch_failed_permanent"})
        sent = _emit({"event": "dispatch_sent"})
        assert failed["outcome"] == DispatchOutcome.FAILED_PERMANENT.value
        assert sent["outcome"] == DispatchOutcome.SENT.value
        assert failed[DISPATCH_OUTCOMES_METRIC] == sent[DISPATCH_OUTCOMES_METRIC] == 1.0

    def test_a_dimension_value_is_rendered_as_a_string_in_the_line(self) -> None:
        """EMF requires it, so an int status has to be coerced — and the coerced value is what
        lands in the log line too."""
        specs = {
            "http_request_completed": (
                MetricSpec("HttpRequests", dimension_fields=("status",), include_provider=False),
            )
        }
        line = _emit({"event": "http_request_completed", "status": 202}, specs)
        assert line["status"] == "202"


class TestAlarmCoverage:
    """These two are the tests that fail when someone renames a log event or lands a new
    dispatch outcome without a metric — the one failure mode a derived table has."""

    def test_every_dispatch_outcome_has_a_metric_row(self) -> None:
        covered = {
            spec.static_dimensions["outcome"]
            for specs in METRIC_SPECS.values()
            for spec in specs
            if spec.name == DISPATCH_OUTCOMES_METRIC
        }
        assert covered == {outcome.value for outcome in DispatchOutcome}

    def test_each_of_the_five_checklist_alarms_has_a_metric_row(self) -> None:
        assert set(CHECKLIST_ALARM_EVENTS) <= set(METRIC_SPECS)

    def test_no_dimension_is_drawn_from_an_identifier_field(self) -> None:
        """A dimension is written to the line in clear and multiplies the billable series
        count, so it may never be a message id, a phone number or a provider SID."""
        forbidden = {"message_id", "to", "phone", "phone_number", "provider_sid", "path"}
        for specs in METRIC_SPECS.values():
            for spec in specs:
                assert not forbidden & set(spec.dimension_fields)
                assert not forbidden & set(spec.static_dimensions)
