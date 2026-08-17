"""AWS End User Messaging wire format → provider-neutral reports.

Unlike Twilio, AWS does not call a webhook: a configuration set publishes delivery events to
an SNS topic, and the number publishes inbound messages to another one; both are consumed from
SQS. This module is the only place that knows the AWS field names (``messageId``,
``messageStatus``, ``originationNumber``…).

Terminality is *not* taken from ``isFinal``: the state machine only ever moves a message on a
status that maps to a terminal target, and a duplicated or retroactive report is already
handled by ``Message.apply_provider_status``. ``isFinal`` is kept in the persisted payload.

An unmapped ``messageStatus`` is logged at error level and treated as non-terminal: it would
otherwise leave the message stuck in 'sent' with no trace of why.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import structlog

from sms.domain.errors import InvalidPhoneNumberError
from sms.domain.model.message import MessageStatus
from sms.domain.model.phone import PhoneNumber
from sms.domain.model.provider_events import ProviderInboundReport, ProviderStatusReport

_logger = structlog.get_logger(__name__)

PROVIDER = "aws"

# messageStatus → our terminal target. Values absent from this table are non-terminal by
# design (the message stays 'sent' until a terminal report arrives).
#
# SUCCESSFUL means "accepted by the carrier", DELIVERED means "accepted by the device". AWS
# documents that the two "may be used interchangeably" depending on the *destination country*,
# without saying which countries — so SUCCESSFUL is deliberately NOT promoted to 'delivered'.
#
# For our case (US toll-free) a real DELIVERED is expected: handset-level delivery receipts are
# available for A2P traffic on toll-free numbers and short codes, while US long codes (10DLC
# included) only get carrier-level receipts. That is industry behaviour rather than an AWS
# guarantee, which is why the mapping stays conservative until the sandbox smoke confirms it.
#
# The failure mode if only SUCCESSFUL ever arrives: messages sit in 'sent' forever. `make
# smoke-aws` is what settles this — it reports the eventType/messageStatus actually received.
_NON_TERMINAL = frozenset({"QUEUED", "PENDING", "ACCEPTED", "SENT", "SUCCESSFUL"})

_TARGET_BY_STATUS = {
    "DELIVERED": MessageStatus.DELIVERED,
    # Retryable-by-nature outcomes: the carrier or the device could not be reached in time.
    "UNREACHABLE": MessageStatus.UNDELIVERED,
    "CARRIER_UNREACHABLE": MessageStatus.UNDELIVERED,
    "TTL_EXPIRED": MessageStatus.UNDELIVERED,
    "UNKNOWN": MessageStatus.UNDELIVERED,
    # Blocked at the destination: undeliverable to this recipient, not a request defect.
    "BLOCKED": MessageStatus.UNDELIVERED,
    "CARRIER_BLOCKED": MessageStatus.UNDELIVERED,
    "SPAM": MessageStatus.UNDELIVERED,
    # Defective request/route, or blocked by our own protect configuration.
    "INVALID": MessageStatus.FAILED,
    "INVALID_MESSAGE": MessageStatus.FAILED,
    "UNROUTABLE": MessageStatus.FAILED,
    "PROTECT_BLOCKED": MessageStatus.FAILED,
    "FAILED": MessageStatus.FAILED,
}


def parse_status_report(event: Mapping[str, Any]) -> ProviderStatusReport | None:
    message_id = event.get("messageId")
    raw_status = str(event.get("messageStatus") or "").upper()
    if not isinstance(message_id, str) or not message_id or not raw_status:
        _logger.error("aws_status_event_invalid", event_keys=sorted(event))
        return None

    target = _TARGET_BY_STATUS.get(raw_status)
    if target is None and raw_status not in _NON_TERMINAL:
        # New or misspelled vocabulary: recorded, never applied. Alert on this — silently
        # treating it as non-terminal is how a message stays 'sent' forever.
        _logger.error(
            "aws_status_unmapped",
            message_id=message_id,
            message_status=raw_status,
            event_type=event.get("eventType"),
        )

    return ProviderStatusReport(
        provider=PROVIDER,
        provider_sid=message_id,
        raw_status=raw_status,
        target_status=target,
        # AWS has no numeric error code: the status itself is the diagnostic. Only recorded
        # for non-delivered outcomes, mirroring Twilio's ErrorCode semantics.
        error_code=raw_status
        if target in (MessageStatus.UNDELIVERED, MessageStatus.FAILED)
        else None,
        # Defensive: keep the events table free of message bodies (PII/retention).
        payload={key: value for key, value in event.items() if "body" not in key.lower()},
    )


def parse_inbound_report(event: Mapping[str, Any]) -> ProviderInboundReport | None:
    message_id = event.get("inboundMessageId")
    body = event.get("messageBody")
    raw_from = event.get("originationNumber")
    raw_to = event.get("destinationNumber")
    if (
        not isinstance(message_id, str)
        or not message_id
        or not isinstance(body, str)
        or not isinstance(raw_from, str)
        or not isinstance(raw_to, str)
    ):
        _logger.error("aws_inbound_invalid", event_keys=sorted(event))
        return None
    try:
        from_number = PhoneNumber.parse(raw_from)
        to_number = PhoneNumber.parse(raw_to)
    except InvalidPhoneNumberError:
        _logger.error("aws_inbound_unparseable_numbers", provider_sid=message_id)
        return None
    return ProviderInboundReport(
        provider=PROVIDER,
        provider_sid=message_id,
        from_number=from_number,
        to_number=to_number,
        body=body,
    )
