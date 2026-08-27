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
class ConsentTrailEntry:
    """A trail event as it is read back, which is deliberately narrower than how it is written.

    No ``consent_text`` and no subject, and that is structural rather than a serialisation
    choice. Two reasons, both about failure modes rather than taste:

    - ``ConsentEvent.__post_init__`` enforces *write* invariants — a grant must carry the text
      shown at opt-in. Re-running those while reading turns one malformed historical row into a
      permanent error for that number, on a route whose whole job is answering questions about
      it, while the consent gate beside it keeps working because it reads a single column.
    - What is never loaded cannot be serialised by accident. D-031 (reading consent answers 200
      with `none`, and the trail carries metadata only) withholds the text and the subject; doing
      it here makes that a property of the query instead of a property of whoever writes the
      response next.
    """

    kind: ConsentKind
    channel: ConsentChannel
    # Calling service, or "inbound:<provider_sid>" for keyword-driven events.
    actor: str
    occurred_at: datetime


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
    # Who consented, as opposed to which service recorded it. `actor` answers the second question
    # and cannot answer the first: it holds the caller's service name, so every event registered
    # through the API carries the same value. A TCPA contestation asks which person clicked, from
    # which address — and when a caller keeps no consent table of its own, this trail is the
    # only place that answer can exist.
    #
    # The domain stores all three verbatim and interprets none of them; what each one has to
    # look like is decided at the HTTP edge, which is the only writer — keyword consent (a START
    # over SMS) has no subject at all and passes None.
    #
    # "Opaque" is right for two of the three and wrong for the middle one. `subject_ref` lives in
    # the caller's namespace, so validating its shape would couple this gateway to one caller's
    # identity model while it serves several; a user-agent is free text by definition. An IP
    # address has a universal format, so the edge validates it — a value that is not an address
    # is not evidence, and nothing downstream would ever catch it.
    subject_ref: str | None = None
    subject_ip: str | None = None
    subject_user_agent: str | None = None

    def __post_init__(self) -> None:
        if not self.actor.strip():
            raise InvalidConsentEventError("Consent event requires a non-empty actor")
        if self.occurred_at.tzinfo is None:
            raise InvalidConsentEventError("Consent event requires an aware (UTC) timestamp")
        if self.kind is ConsentKind.GRANTED and not (self.consent_text or "").strip():
            raise InvalidConsentEventError(
                "Granting consent requires the text shown at opt-in (audit trail)"
            )
