"""CloudWatch Embedded Metric Format (EMF), derived from the log events the application
already emits. Runs as a structlog processor; no use case is aware of it.

Why derived rather than instrumented: every condition worth alarming on is already logged
under a stable event name — the five alarms in docs/deploy-checklist.md quote those names
verbatim. A metrics port injected into the eleven use cases would have added a second write
alongside each of those log calls, free to drift from it. A mapping table has one failure mode
instead (a renamed event silently loses its metric), and that one is closed by tests that drive
the real code path rather than assert the table's contents.

Why EMF rather than a /metrics endpoint: three of the four processes (worker, beat, events
consumer) serve no HTTP, and four of the five alarms fire from exactly those. EMF is a line on
stdout, so it works identically in all four, needs no new runtime dependency, no scrape target
and no service discovery for scaled workers (D-028).

The EMF contract this module has to satisfy, since CloudWatch silently ignores a malformed
line: ``_aws.Timestamp`` in milliseconds since the epoch, every dimension key present as a
top-level member with a *string* value, and every metric name present as a top-level member
with a numeric one. Dimensions apply per directive, so metrics on the same line that need
different dimension sets go into separate directives.

Cardinality is a cost and a privacy constraint at once: each unique metric-plus-dimension
combination is a separate billable custom metric, and a dimension is written to the log line
in clear. Dimension values are therefore drawn only from closed sets — an outcome enum, a
route template, a configured provider name — never from a message id or a phone number.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING

from structlog.typing import EventDict, WrappedLogger

from sms.application.dispatch_message import DispatchOutcome

if TYPE_CHECKING:
    # Type-only: settings.py imports resolve_log_level from config.logging, which imports this
    # module, so a runtime import of Settings here would close the cycle.
    from sms.config.settings import Settings

_MILLISECONDS_PER_SECOND = 1000.0


@dataclass(frozen=True, slots=True)
class MetricSpec:
    """One metric extracted from one log event."""

    name: str
    unit: str = "Count"
    # Log-event field holding the value. None means "count this occurrence as 1", which is what
    # an alarm on an error event wants: the event happening *is* the measurement.
    value_field: str | None = None
    # Dimensions fixed by which event produced the metric — the eight dispatch outcomes share
    # one metric name and are told apart by this, so "failed_permanent rate" has a denominator.
    static_dimensions: Mapping[str, str] = field(default_factory=dict)
    # Dimensions whose values come from the log event itself.
    dimension_fields: tuple[str, ...] = ()
    # The provider in play, as a dimension. On for anything on the message path: an alarm has
    # to be scopeable to one provider, and a provider switch should read as a break in the
    # series rather than a silent continuation. Off for HTTP metrics, where it would fragment
    # every series on a switch for no diagnostic gain.
    include_provider: bool = True


# Every DispatchOutcome, keyed by the log event that reports it. Two events map to SKIPPED
# (the crash guard and the purged-body guard) — deliberate: they are the same outcome for an
# operator, and the log line keeps them apart. A test iterates DispatchOutcome and fails if a
# new outcome lands without a row here, which is the failure this table would otherwise hide.
_DISPATCH_OUTCOME_EVENTS: Mapping[str, DispatchOutcome] = {
    "dispatch_sent": DispatchOutcome.SENT,
    "dispatch_message_not_found": DispatchOutcome.NOT_FOUND,
    "dispatch_skipped": DispatchOutcome.SKIPPED,
    "dispatch_body_purged": DispatchOutcome.SKIPPED,
    "dispatch_canceled_no_consent": DispatchOutcome.CANCELED_NO_CONSENT,
    "dispatch_rate_limited": DispatchOutcome.RATE_LIMITED,
    "dispatch_failed_permanent": DispatchOutcome.FAILED_PERMANENT,
    "dispatch_retry_scheduled": DispatchOutcome.RETRY_SCHEDULED,
    "dispatch_retries_exhausted": DispatchOutcome.FAILED_RETRIES_EXHAUSTED,
}

DISPATCH_OUTCOMES_METRIC = "DispatchOutcomes"

# The five alarms of docs/deploy-checklist.md section 6, plus the two the AWS-specific half of
# that section names. Keyed by log event name; the value is what that event measures.
#
# Read-only: a process-wide table that a caller could mutate would let one code path silently
# change what every other one measures. It also has to be immutable to serve as a dataclass
# default below.
METRIC_SPECS: Mapping[str, tuple[MetricSpec, ...]] = MappingProxyType(
    {
        **{
            event: (
                MetricSpec(
                    DISPATCH_OUTCOMES_METRIC,
                    static_dimensions={"outcome": outcome.value},
                ),
            )
            for event, outcome in _DISPATCH_OUTCOME_EVENTS.items()
        },
        # Alarm 1: a message stuck in 'sending'. Never resent by design (D-006), so this metric is
        # the only way a human learns there is something to reconcile with the provider.
        "message_requires_reconciliation": (MetricSpec("MessagesRequiringReconciliation"),),
        # Alarm 2: a delivery report that matched no message even after the lookup budget.
        "status_event_unmatched": (MetricSpec("StatusEventsUnmatched"),),
        # Alarm 4: the monthly spend limit. Retrying is useless until a human raises it (D-022).
        "aws_quota_exhausted": (MetricSpec("AwsQuotaExhausted"),),
        # Alarm 5: the beat heartbeat. SweepRuns counts the run itself, not what it found, which is
        # what makes "no data" mean "the beat is dead" instead of "nothing needed sweeping".
        "sweep_completed": (
            MetricSpec("SweepRuns"),
            MetricSpec("SweepRequeued", value_field="requeued"),
        ),
        # Volume, deliberately NOT a heartbeat: this event only fires when something was actually
        # due, so an idle-but-healthy gateway emits it never. Alarm 5 uses SweepRuns.
        "held_messages_released": (MetricSpec("HeldMessagesReleased", value_field="count"),),
        # Volume of one-time codes accepted. The only send path that crosses the consent gate
        # without consent, so "how much of it is happening" is a compliance question, not just an
        # operational one.
        "verification_accepted": (MetricSpec("VerificationsAccepted"),),
        # The destination ceiling firing. Expected in small numbers; a spike is either an attack
        # on one handset or the caller's own retry logic misbehaving, and both want a human.
        "verification_rate_limited": (MetricSpec("VerificationsRateLimited"),),
        # The ceiling could not be counted, so the send was refused (D-032). This one is the
        # reason failing closed is defensible: it converts an outage into a visible refusal
        # instead of a quiet drop in signups. Anything above zero means phone signup is down.
        "verification_unavailable": (MetricSpec("VerificationsUnavailable"),),
        # A messageStatus outside the 18 documented values. D-021 refuses to promote a status it
        # has not classified, so the vocabulary drifting is a code change waiting to be made.
        "aws_status_unmapped": (MetricSpec("AwsStatusUnmapped"),),
        # The R1 detector. If our route emits only SUCCESSFUL and never DELIVERED, every message
        # sits in 'sent' until the 72-hour UNKNOWN arrives; this rising with no matching
        # StatusEventsApplied says so on the first real send instead of three days later (D-021).
        "status_event_not_terminal": (MetricSpec("StatusEventsNotTerminal"),),
        # The acceptance path's latency: design.md claims a p95 under 200ms and nothing measured
        # it until now. Dimensioned by route *template* — adapters/inbound/http/metrics.py has
        # the reason a raw path may never be a dimension. No provider dimension: an HTTP series
        # has nothing to do with the SMS provider and would only fragment on a switch.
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
        ),
    }
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class MetricsConfig:
    namespace: str
    # Dimension value, not a switch: nothing here behaves differently per provider.
    provider: str
    specs: Mapping[str, tuple[MetricSpec, ...]] = METRIC_SPECS
    # Injected so a test can pin the emitted timestamp exactly, as everywhere else in the
    # codebase that reads the clock.
    clock: Callable[[], datetime] = _utc_now


def metrics_config(settings: Settings) -> MetricsConfig | None:
    """The configuration for this process, or None when metrics are switched off."""
    if not settings.metrics_enabled:
        return None
    return MetricsConfig(
        namespace=settings.metrics_namespace,
        provider=settings.provider,
    )


def _resolve_value(spec: MetricSpec, event_dict: EventDict) -> float | None:
    if spec.value_field is None:
        return 1.0
    raw = event_dict.get(spec.value_field)
    # bool is an int subclass, and a True counted as 1 would be a measurement nobody meant.
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    return float(raw)


def _resolve_dimensions(
    spec: MetricSpec, event_dict: EventDict, provider: str
) -> dict[str, str] | None:
    """Dimension key -> value, or None when the event cannot supply one of them.

    A metric with a missing dimension is dropped rather than emitted without it: the two would
    be different series in CloudWatch, and silently merging them corrupts the one that matters.
    """
    dimensions = dict(spec.static_dimensions)
    if spec.include_provider:
        dimensions["provider"] = provider
    for name in spec.dimension_fields:
        raw = event_dict.get(name)
        if raw is None or isinstance(raw, dict | list | tuple):
            return None
        dimensions[name] = str(raw)
    return dimensions


def _build_emf(
    specs: tuple[MetricSpec, ...], event_dict: EventDict, config: MetricsConfig
) -> dict[str, object] | None:
    directives: dict[tuple[str, ...], list[dict[str, str]]] = {}
    values: dict[str, float] = {}
    dimension_values: dict[str, str] = {}

    for spec in specs:
        value = _resolve_value(spec, event_dict)
        if value is None:
            continue
        dimensions = _resolve_dimensions(spec, event_dict, config.provider)
        if dimensions is None:
            continue
        # Sorted for a deterministic line; CloudWatch treats a dimension set as unordered.
        keys = tuple(sorted(dimensions))
        directives.setdefault(keys, []).append({"Name": spec.name, "Unit": spec.unit})
        values[spec.name] = value
        dimension_values.update(dimensions)

    if not values:
        return None
    return {
        "_aws": {
            "Timestamp": int(config.clock().timestamp() * _MILLISECONDS_PER_SECOND),
            "CloudWatchMetrics": [
                {
                    "Namespace": config.namespace,
                    "Dimensions": [list(keys)],
                    "Metrics": metrics,
                }
                for keys, metrics in directives.items()
            ],
        },
        **dimension_values,
        **values,
    }


def add_emf_metrics(
    config: MetricsConfig,
) -> Callable[[WrappedLogger, str, EventDict], EventDict]:
    """Build the processor that turns a mapped log event into a metric-carrying line.

    The metric rides on the event that produced it rather than on a line of its own: one write
    instead of two, and the metric keeps the context (request_id, message_id) that makes it
    diagnosable. An unmapped event is returned untouched.
    """

    def processor(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
        name = event_dict.get("event")
        if not isinstance(name, str):
            return event_dict
        specs = config.specs.get(name)
        if specs is None:
            return event_dict
        try:
            emf = _build_emf(specs, event_dict, config)
        except Exception:
            # A metric must never take down the code it measures. This runs inside a use case's
            # own log call — DispatchMessage logs between two commits — so an exception here
            # would abort work that has nothing to do with observability. The event still goes
            # out without its envelope, which is both the safe degradation and the evidence.
            return event_dict
        if emf is None:
            return event_dict
        return {**event_dict, **emf}

    return processor
