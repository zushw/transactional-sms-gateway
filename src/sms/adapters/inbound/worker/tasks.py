"""Celery tasks. Thin adapters: every decision lives in the application use cases; the task
layer only wires components, translates ids and drives the retry schedule.

Retry policy for transient provider errors: exponential backoff with full jitter
(base 2^retries seconds, plus up to the same amount of jitter), bounded by
``settings.dispatch_max_retries``. The use case has already requeued the message
(sending → queued) before RETRY_SCHEDULED is returned, so a retried task goes through the
normal dispatch path again.
"""

from __future__ import annotations

import random
import uuid
from datetime import datetime
from functools import lru_cache
from typing import Any

from sms.adapters.inbound.worker.main import app
from sms.adapters.outbound.twilio.events import parse_inbound_report, parse_status_report
from sms.application.dispatch_message import DispatchOutcome
from sms.application.process_inbound_message import ProcessInboundOutcome
from sms.application.process_status_event import ProcessStatusOutcome
from sms.config.composition import AppComponents, build_components
from sms.config.settings import load_settings
from sms.domain.model.ids import MessageId

_BACKOFF_CAP_SECONDS = 60.0
# A DLR can arrive before the dispatch transaction that persists the SID commits; retry the
# lookup briefly before recording the event as unmatched.
STATUS_EVENT_LOOKUP_MAX_RETRIES = 5


@lru_cache(maxsize=1)
def _components() -> AppComponents:
    """Per-worker-process composition root (built lazily on first task execution)."""
    return build_components(load_settings())


def _retry_countdown(retries: int) -> float:
    base = min(float(2**retries), _BACKOFF_CAP_SECONDS)
    return base + random.uniform(0, base)


# Justification for the ignore[untyped-decorator] on each decorator: celery publishes no
# type hints, so @app.task is untyped and would otherwise strip the function's own typing.
@app.task(bind=True, name="sms.send.dispatch_message")  # type: ignore[untyped-decorator]
def dispatch_message(self: Any, message_id: str) -> str:
    components = _components()
    max_retries = components.settings.dispatch_max_retries
    result = components.dispatch_message_use_case().execute(
        MessageId(uuid.UUID(message_id)),
        has_retries_left=self.request.retries < max_retries,
    )
    if result.outcome is DispatchOutcome.RETRY_SCHEDULED:
        raise self.retry(countdown=_retry_countdown(self.request.retries), max_retries=max_retries)
    if result.outcome is DispatchOutcome.RATE_LIMITED:
        # Deliberately NOT self.retry(): waiting for an MPS token is not a failure and must
        # not consume the transient-error retry budget (D-015). Fresh task, small jitter to
        # spread workers contending for the same bucket.
        countdown = (result.retry_after_seconds or 1.0) + random.uniform(0, 0.5)
        dispatch_message.apply_async(args=[message_id], countdown=countdown, queue="send")
    return result.outcome.value


@app.task(name="sms.send.release_held_messages")  # type: ignore[untyped-decorator]
def release_held_messages() -> int:
    return _components().release_held_messages_use_case().execute()


# These two tasks carry Twilio's raw form payload: they are fed by the Twilio webhook router.
# AWS delivery events and inbound messages never pass through here — they are consumed from
# SQS by sms.adapters.inbound.aws_events, which parses and calls the same use cases.
@app.task(bind=True, name="sms.events.process_status_event")  # type: ignore[untyped-decorator]
def process_status_event(self: Any, params: dict[str, str], received_at_iso: str) -> str:
    report = parse_status_report(params)
    if report is None:
        return ProcessStatusOutcome.INVALID.value
    outcome = (
        _components()
        .process_status_event_use_case()
        .execute(
            report,
            datetime.fromisoformat(received_at_iso),
            allow_retry=self.request.retries < STATUS_EVENT_LOOKUP_MAX_RETRIES,
        )
    )
    if outcome is ProcessStatusOutcome.NOT_FOUND_RETRY:
        raise self.retry(
            countdown=2.0 * (self.request.retries + 1),
            max_retries=STATUS_EVENT_LOOKUP_MAX_RETRIES,
        )
    return outcome.value


@app.task(name="sms.events.process_inbound_message")  # type: ignore[untyped-decorator]
def process_inbound_message(params: dict[str, str], received_at_iso: str) -> str:
    report = parse_inbound_report(params)
    if report is None:
        return ProcessInboundOutcome.INVALID.value
    outcome = (
        _components()
        .process_inbound_message_use_case()
        .execute(report, datetime.fromisoformat(received_at_iso))
    )
    return outcome.value


@app.task(name="sms.maintenance.sweep_stuck_messages")  # type: ignore[untyped-decorator]
def sweep_stuck_messages() -> dict[str, int]:
    result = _components().sweep_stuck_messages_use_case().execute()
    return {
        "failed_for_reconciliation": result.failed_for_reconciliation,
        "requeued": result.requeued,
    }


@app.task(name="sms.maintenance.purge_message_bodies")  # type: ignore[untyped-decorator]
def purge_message_bodies() -> dict[str, int]:
    result = _components().purge_message_bodies_use_case().execute()
    return {"messages": result.messages_purged, "inbound": result.inbound_purged}
