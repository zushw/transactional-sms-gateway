"""Long-polling SQS consumer for AWS delivery reports and inbound messages.

Delivery guarantees drive the whole design:

- SQS is at-least-once and unordered, so processing must be idempotent. It already is: the
  message state machine records duplicate/retroactive reports without applying them, and the
  inbound table dedupes on ``provider_sid``.
- A message is deleted **only after** the use case committed. Anything else (deleting first,
  or handing the payload to Celery and deleting) reintroduces the loss window the queue exists
  to remove. Failures simply leave the message to reappear after the visibility timeout, and
  the queue's redrive policy sends a persistent poison pill to the DLQ.
- A delivery report can arrive before the dispatch transaction that persists the SID commits.
  That race is *not* a poison pill: while the receive count is within
  ``max_lookup_receives`` the message is released early (short visibility timeout) to be
  retried; past that budget it is processed with ``allow_retry=False``, which records it as
  unmatched, and deleted — so a normal race never reaches the DLQ.

Both subscriptions are handled whether or not raw message delivery is enabled: the SNS
envelope is unwrapped when present. The inbound subscription is expected to keep the envelope
(its payload carries no timestamp of its own, so the envelope's is the only ordering signal).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import structlog

from sms.adapters.outbound.aws.events import parse_inbound_report, parse_status_report
from sms.application.process_inbound_message import ProcessInboundMessage
from sms.application.process_status_event import ProcessStatusEvent, ProcessStatusOutcome
from sms.config.composition import AppComponents

_logger = structlog.get_logger(__name__)

_MILLISECONDS_PER_SECOND = 1000.0


class _Disposition(StrEnum):
    """What to do with an SQS message once the handler is done with it."""

    DELETE = "delete"
    # Keep it on the queue but make it visible again quickly (lost race with the dispatch
    # commit). Deliberately not a failure: it must not count as a poison pill.
    RETRY_SOON = "retry_soon"


@dataclass(frozen=True, slots=True)
class SqsConsumerConfig:
    dlr_queue_url: str
    inbound_queue_url: str
    wait_time_seconds: int = 20
    max_messages: int = 10
    # How long a delivery report that lost the race with the dispatch commit waits before
    # being retried. Kept short: the commit lands in milliseconds.
    lookup_retry_visibility_seconds: int = 2
    # Receives allowed for that race before we give up and record the report as unmatched.
    # Must stay below the queue's maxReceiveCount so the race never reaches the DLQ: that value
    # is 10, in deploy/events.yaml, and raising this one past it turns the ordinary
    # DLR/dispatch race into a poison pill. Nothing enforces the relation — the two live in
    # different languages — so changing either one means reading the other.
    max_lookup_receives: int = 5


class SqsEventConsumer:
    def __init__(
        self,
        *,
        components: AppComponents,
        sqs_client: Any,
        config: SqsConsumerConfig,
    ) -> None:
        self._components = components
        self._sqs = sqs_client
        self._config = config

    def poll_once(self) -> int:
        """Run one polling cycle over both queues. Returns how many messages were handled."""
        handled = self._drain(
            self._config.dlr_queue_url,
            self._handle_status_event,
        )
        handled += self._drain(
            self._config.inbound_queue_url,
            self._handle_inbound_message,
        )
        return handled

    def _drain(
        self,
        queue_url: str,
        handle: Callable[[str, Mapping[str, Any], datetime, int], _Disposition],
    ) -> int:
        response = self._sqs.receive_message(
            QueueUrl=queue_url,
            MaxNumberOfMessages=self._config.max_messages,
            WaitTimeSeconds=self._config.wait_time_seconds,
            MessageSystemAttributeNames=["ApproximateReceiveCount", "SentTimestamp"],
        )
        messages: list[dict[str, Any]] = response.get("Messages") or []
        for sqs_message in messages:
            receipt_handle = sqs_message["ReceiptHandle"]
            try:
                payload, received_at = self._unwrap(sqs_message)
            except (ValueError, KeyError, TypeError):
                _logger.exception("aws_event_undecodable", queue_url=queue_url)
                # Malformed beyond parsing: leave it to the redrive policy (DLQ), never delete
                # silently — an unreadable event must stay visible somewhere.
                continue
            receive_count = _receive_count(sqs_message)
            try:
                disposition = handle(queue_url, payload, received_at, receive_count)
            except Exception:
                # Never let one bad event kill the consumer: it stays on the queue and either
                # succeeds on redelivery or lands in the DLQ.
                _logger.exception("aws_event_processing_failed", queue_url=queue_url)
                continue
            if disposition is _Disposition.DELETE:
                self._sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt_handle)
            else:
                self._sqs.change_message_visibility(
                    QueueUrl=queue_url,
                    ReceiptHandle=receipt_handle,
                    VisibilityTimeout=self._config.lookup_retry_visibility_seconds,
                )
        return len(messages)

    def _handle_status_event(
        self,
        queue_url: str,
        payload: Mapping[str, Any],
        received_at: datetime,
        receive_count: int,
    ) -> _Disposition:
        report = parse_status_report(payload)
        if report is None:
            # Unparseable but well-formed JSON: recording is impossible (no SID), so drop it
            # after logging rather than looping forever.
            _logger.error("aws_status_event_discarded", queue_url=queue_url)
            return _Disposition.DELETE
        use_case: ProcessStatusEvent = self._components.process_status_event_use_case()
        allow_retry = receive_count <= self._config.max_lookup_receives
        outcome = use_case.execute(report, received_at, allow_retry=allow_retry)
        if outcome is ProcessStatusOutcome.NOT_FOUND_RETRY:
            _logger.info("aws_status_event_awaiting_dispatch", provider_sid=report.provider_sid)
            return _Disposition.RETRY_SOON
        _logger.info(
            "aws_status_event_processed",
            provider_sid=report.provider_sid,
            provider_status=report.raw_status,
            outcome=outcome.value,
        )
        return _Disposition.DELETE

    def _handle_inbound_message(
        self,
        queue_url: str,
        payload: Mapping[str, Any],
        received_at: datetime,
        receive_count: int,
    ) -> _Disposition:
        report = parse_inbound_report(payload)
        if report is None:
            _logger.error("aws_inbound_discarded", queue_url=queue_url)
            return _Disposition.DELETE
        use_case: ProcessInboundMessage = self._components.process_inbound_message_use_case()
        outcome = use_case.execute(report, received_at)
        _logger.info(
            "aws_inbound_processed",
            provider_sid=report.provider_sid,
            outcome=outcome.value,
        )
        return _Disposition.DELETE

    def _unwrap(self, sqs_message: Mapping[str, Any]) -> tuple[dict[str, Any], datetime]:
        """Return the event payload and the best available receive timestamp.

        Handles both subscription modes: with raw message delivery the body *is* the event;
        without it, the event sits as a JSON string inside the SNS envelope's ``Message``.
        """
        body: dict[str, Any] = json.loads(sqs_message["Body"])
        if body.get("Type") == "Notification" and isinstance(body.get("Message"), str):
            envelope_timestamp = _parse_iso8601(body.get("Timestamp"))
            return json.loads(body["Message"]), envelope_timestamp or self._received_at(body)
        return body, self._received_at(body)

    def _received_at(self, event: Mapping[str, Any]) -> datetime:
        raw = event.get("eventTimestamp")
        if isinstance(raw, int | float):
            return datetime.fromtimestamp(raw / _MILLISECONDS_PER_SECOND, tz=UTC)
        return self._components.clock.now()


def _receive_count(sqs_message: Mapping[str, Any]) -> int:
    attributes: Mapping[str, Any] = sqs_message.get("Attributes") or {}
    raw = attributes.get("ApproximateReceiveCount")
    if not isinstance(raw, str | int):
        return 1
    try:
        return int(raw)
    except ValueError:
        return 1


def _parse_iso8601(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
