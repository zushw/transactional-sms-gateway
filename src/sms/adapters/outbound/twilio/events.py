"""Twilio wire format → provider-neutral reports.

Twilio delivers both callbacks as ``application/x-www-form-urlencoded`` bodies; the router
coerces them to ``dict[str, str]`` and this module is the only place that knows the field
names (``MessageSid``, ``MessageStatus``, ``ErrorCode``, ``From``, ``To``, ``Body``).

Returning ``None`` means "this payload is not a usable report" — the caller records it as
invalid. Nothing here raises.
"""

from __future__ import annotations

from collections.abc import Mapping

import structlog

from sms.domain.errors import InvalidPhoneNumberError
from sms.domain.model.message import MessageStatus
from sms.domain.model.phone import PhoneNumber
from sms.domain.model.provider_events import ProviderInboundReport, ProviderStatusReport

_logger = structlog.get_logger(__name__)

PROVIDER = "twilio"

# Terminal statuses we act on; anything else (queued/sending/sent/accepted…) is recorded but
# never applied — our own 'sent' was set when Twilio accepted the create.
_TARGET_BY_STATUS = {
    "delivered": MessageStatus.DELIVERED,
    "undelivered": MessageStatus.UNDELIVERED,
    "failed": MessageStatus.FAILED,
}


def parse_status_report(params: Mapping[str, str]) -> ProviderStatusReport | None:
    sid = params.get("MessageSid") or params.get("SmsSid")
    raw_status = (params.get("MessageStatus") or params.get("SmsStatus") or "").lower()
    if not sid or not raw_status:
        _logger.error("twilio_status_event_invalid", params_keys=sorted(params))
        return None
    return ProviderStatusReport(
        provider=PROVIDER,
        provider_sid=sid,
        raw_status=raw_status,
        target_status=_TARGET_BY_STATUS.get(raw_status),
        error_code=params.get("ErrorCode"),
        # Defensive: a message body must never reach the events table (PII/retention).
        payload={key: value for key, value in params.items() if key.lower() != "body"},
    )


def parse_inbound_report(params: Mapping[str, str]) -> ProviderInboundReport | None:
    sid = params.get("MessageSid") or params.get("SmsSid")
    body = params.get("Body")
    raw_from = params.get("From")
    raw_to = params.get("To")
    if not sid or body is None or not raw_from or not raw_to:
        _logger.error("twilio_inbound_invalid", params_keys=sorted(params))
        return None
    try:
        from_number = PhoneNumber.parse(raw_from)
        to_number = PhoneNumber.parse(raw_to)
    except InvalidPhoneNumberError:
        _logger.error("twilio_inbound_unparseable_numbers", provider_sid=sid)
        return None
    return ProviderInboundReport(
        provider=PROVIDER,
        provider_sid=sid,
        from_number=from_number,
        to_number=to_number,
        body=body,
    )
