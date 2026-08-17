"""Consent trail: append-only events; current state = latest event per phone number."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sms.domain.errors import DomainError
from sms.domain.model.phone import PhoneNumber


class ConsentKind(StrEnum):
    GRANTED = "granted"
    REVOKED = "revoked"


class ConsentChannel(StrEnum):
    API = "api"
    SMS_KEYWORD = "sms_keyword"
    # The provider refused the send because the destination is opted out on its side. The
    # revocation happened out of band (a STOP we never saw), so this is the only trail we get.
    PROVIDER_BLOCK = "provider_block"


class ConsentStatus(StrEnum):
    """Derived state: latest event kind, or NONE when no event exists."""

    GRANTED = "granted"
    REVOKED = "revoked"
    NONE = "none"


class InvalidConsentEventError(DomainError):
    code = "invalid_consent_event"


@dataclass(frozen=True, slots=True)
class ConsentEvent:
    id: uuid.UUID
    phone_number: PhoneNumber
    kind: ConsentKind
    channel: ConsentChannel
    # Text shown to the end user when consent was collected (audit requirement). Required for
    # API-granted consent; for keyword-driven events it is the inbound body (e.g. "START").
    consent_text: str | None
    # Calling service name, or "inbound:<provider_sid>" for keyword-driven events.
    actor: str
    occurred_at: datetime

    def __post_init__(self) -> None:
        if not self.actor.strip():
            raise InvalidConsentEventError("Consent event requires a non-empty actor")
        if self.occurred_at.tzinfo is None:
            raise InvalidConsentEventError("Consent event requires an aware (UTC) timestamp")
        if self.kind is ConsentKind.GRANTED and not (self.consent_text or "").strip():
            raise InvalidConsentEventError(
                "Granting consent requires the text shown at opt-in (audit trail)"
            )
