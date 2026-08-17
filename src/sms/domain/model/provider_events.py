"""Provider status event: every delivery report we receive, applied or not.

Duplicated and out-of-order webhooks are expected; keeping every event (with the ``applied``
flag) is what makes delivery debuggable after the fact.

The two ``*Report`` dataclasses below are the provider-neutral shape the use cases consume.
Each provider adapter owns a parser that turns its own wire format (Twilio's form-encoded
callback, AWS's event JSON) into these types, so no provider field name ever reaches the
application layer.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sms.domain.model.message import MessageStatus
from sms.domain.model.phone import PhoneNumber


@dataclass(eq=False, slots=True)
class ProviderStatusEvent:
    id: uuid.UUID
    provider: str
    provider_message_sid: str
    status: str
    error_code: str | None
    # Raw callback payload (message body, if ever present, is stripped before this point).
    payload: dict[str, object]
    received_at: datetime
    applied: bool


@dataclass(frozen=True, slots=True)
class ProviderStatusReport:
    """One delivery report, normalized.

    ``target_status`` is None for non-terminal reports (queued/sending/accepted...): they are
    recorded for audit but never applied — our own 'sent' was set when the provider accepted
    the send call. ``raw_status`` keeps the provider's own wording for the audit trail.
    """

    provider: str
    provider_sid: str
    raw_status: str
    target_status: MessageStatus | None
    error_code: str | None
    payload: dict[str, object]


@dataclass(frozen=True, slots=True)
class ProviderInboundReport:
    """One inbound (mobile-originated) message, normalized."""

    provider: str
    provider_sid: str
    from_number: PhoneNumber
    to_number: PhoneNumber
    body: str
