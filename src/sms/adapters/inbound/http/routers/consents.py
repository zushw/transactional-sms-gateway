"""Consent endpoints: grant and revoke, both appended to the auditable trail."""

from __future__ import annotations

import ipaddress
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query, status
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from sms.adapters.inbound.http.deps import Components, Requester
from sms.adapters.inbound.http.schemas import ErrorResponse
from sms.application.get_consent import TRAIL_LIMIT

router = APIRouter(prefix="/v1/consents", tags=["consents"])

# The three subject columns of migration 0004, typed once so the schema and the table cannot
# drift apart. All three strip surrounding whitespace and reject the empty result: without that,
# "" and "   " persist as non-NULL and "no subject" ends up with two representations, so the
# query looking for events that carry a subject finds ones that do not.
#
# An explicit null is *not* the empty string, and is accepted exactly like an absent key. That
# matters more than it looks: a caller building the body with all three keys always present,
# filling null where it has no value, is a normal shape — and rejecting it would reproduce the
# extra="forbid" failure this migration existed to remove.

# 128 for a reference in the caller's own namespace. Genuinely opaque — validating its shape
# would couple this gateway to one caller's identity model while it serves several.
SubjectRef = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


def _one_ip_address(value: str) -> str:
    """Reject anything that is not a single IP address, and store the canonical form.

    Measuring the length is not enough, and that is the whole reason this exists. 45 characters
    is the longest textual IPv6 address, so a longer value cannot be an address — but a short
    `X-Forwarded-For` chain like "203.0.113.7, 198.51.100.4" is 25 characters and would pass a
    length check, then sit in the trail looking like an address.

    Nothing downstream reads this column, the table is never purged, and no alarm inspects
    content: a wrong value here is written in silence and surfaces years later, in front of the
    one reader who needed it to be right. So the field is validated, not measured.

    Splitting a chain and keeping one hop is deliberately **not** done. Which hop is the client
    depends on the caller's proxy topology and where its trust boundary sits; guessing wrong
    records a different person's address as evidence. Reject, do not repair — a caller with no
    clean address omits the field, which is what the keyword and backfill paths already do.

    Unmapping an IPv4-mapped address **is** done, and the two are not in tension. A node with no
    proxy in front of it reports ``::ffff:203.0.113.7``, which is the same address as
    ``203.0.113.7`` by definition (RFC 4291 §2.5.5.2) — the conversion is lossless and has one
    possible answer. Picking a hop out of a chain has several, and only the caller knows which.
    Without this, the same address arriving through two paths would be stored two ways and would
    not compare equal, which is the whole point of storing a canonical form.
    """
    try:
        parsed = ipaddress.ip_address(value)
        if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
            parsed = parsed.ipv4_mapped
        return str(parsed)
    except ValueError:
        raise ValueError(
            "must be a single IP address (IPv4 or IPv6), not an X-Forwarded-For chain; "
            "omit the field when no address is available"
        ) from None


SubjectIp = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1), AfterValidator(_one_ip_address)
]
# The column itself is unbounded Text: a truncated user-agent is corrupted evidence, so the
# value is stored whole. This cap is not a functional limit — it sits far above any real
# user-agent — but an unbounded field writing into a table that is never purged needs a ceiling.
# Unlike the address, there is no format here to validate: a user-agent is free text by
# definition.
SubjectUserAgent = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)
]


class RegisterConsentRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "phone_number": "+14155552671",
                    "consent_text": "I agree to receive account verification codes by SMS.",
                    "subject_ref": "user:12345",
                    "subject_ip": "203.0.113.7",
                    "subject_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                }
            ]
        },
    )

    phone_number: str = Field(description="Destination number; normalized to E.164")
    consent_text: str = Field(
        min_length=1,
        description="Exact text shown to the end user at opt-in (kept for audit)",
    )
    # Who consented, as opposed to which service reported it. The three types above carry the
    # rules and the reasoning.
    subject_ref: SubjectRef | None = Field(
        default=None,
        description="Who consented, in the caller's own namespace (e.g. `user:12345`). "
        "Opaque here. Omit it when there is no subject to name — consent granted by an SMS "
        "keyword has none.",
    )
    subject_ip: SubjectIp | None = Field(
        default=None,
        description="Address the acceptance came from, validated: **one** IPv4 or IPv6 "
        "address, never an `X-Forwarded-For` chain. Resolve the client address before "
        "sending. An IPv4-mapped address (`::ffff:203.0.113.7`) is stored unmapped, so the "
        "same address reaching us through different paths compares equal. Send `null` — or "
        "omit the key — when there is no address; both are accepted and mean the same thing.",
    )
    subject_user_agent: SubjectUserAgent | None = Field(
        default=None,
        description="User-agent of the browser that displayed the checkbox. Stored whole — "
        "truncating it would corrupt the evidence it exists to be. The limit is an abuse "
        "guard on a table that is never purged, set far above any real user-agent.",
    )


class ConsentResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "phone_number": "+14155552671",
                    "status": "granted",
                    "occurred_at": "2026-08-14T12:00:00Z",
                }
            ]
        }
    )

    phone_number: str
    status: str
    occurred_at: datetime


class ConsentEventOut(BaseModel):
    """One event of the trail, metadata only.

    `consent_text` and the three subject columns are deliberately **not** here. Every API key in
    this gateway carries the same authority (there is no per-key scope yet), so returning an
    address and a user-agent would hand personal data to any calling service for any number.
    Whoever needs them for a contestation reads the table; widening this payload is a decision to
    take on purpose, not a default to drift into.
    """

    kind: str = Field(description="granted or revoked")
    channel: str = Field(description="api, sms_keyword or provider_block")
    actor: str = Field(description="Calling service, or `inbound:<sid>` for a keyword event")
    occurred_at: datetime


class ConsentStateResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "phone_number": "+14155552671",
                    "status": "granted",
                    "occurred_at": "2026-08-14T12:00:00Z",
                    "trail": None,
                }
            ]
        }
    )

    phone_number: str
    status: str = Field(
        description="granted, revoked, or none when the number has no trail at all. A number "
        "that was never seen is `none` with 200 — not a 404, which stays reserved for a route "
        "or resource that does not exist."
    )
    occurred_at: datetime | None = Field(
        description="When the most recent event happened; null when there is no trail"
    )
    trail: list[ConsentEventOut] | None = Field(
        description="Only present with `include_trail=true`. `null` means it was not asked "
        f"for; `[]` means it was and there is nothing. At most {TRAIL_LIMIT} events, newest "
        "first."
    )
    truncated: bool = Field(
        description="True when the number has more events than the trail carries. The cap keeps "
        "the newest, so what is missing is the oldest — including the original opt-in grant. "
        "False whenever the trail was not requested."
    )


@router.get(
    "/{phone_number}",
    response_model=ConsentStateResponse,
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": ErrorResponse},
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse},
    },
    summary="Read the consent state of a destination number",
)
def get_consent(
    phone_number: str,
    requester: Requester,
    components: Components,
    include_trail: Annotated[
        bool,
        Query(description="Return the events behind the status, newest first"),
    ] = False,
) -> ConsentStateResponse:
    """Read the current consent state, and on request the trail behind it.

    **This does not replace handling `422` when sending.** Consent can be revoked between this
    lookup and the `POST /v1/messages` that follows — a `STOP` needs no warning — so a `granted`
    here is what was true when it was read, not a guarantee about the next request. The lookup
    exists so a caller can show an opt-in control instead of an error, not to skip the error.
    """
    view = components.get_consent_use_case().execute(
        phone=phone_number, actor=requester, include_trail=include_trail
    )
    return ConsentStateResponse(
        phone_number=view.phone_number.value,
        status=view.status.value,
        occurred_at=view.occurred_at,
        truncated=view.truncated,
        trail=(
            None
            if view.trail is None
            else [
                ConsentEventOut(
                    kind=event.kind.value,
                    channel=event.channel.value,
                    actor=event.actor,
                    occurred_at=event.occurred_at,
                )
                for event in view.trail
            ]
        ),
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=ConsentResponse,
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": ErrorResponse},
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse},
    },
    summary="Register consent for a destination number",
)
def register_consent(
    payload: RegisterConsentRequest, requester: Requester, components: Components
) -> ConsentResponse:
    event = components.register_consent_use_case().execute(
        phone=payload.phone_number,
        consent_text=payload.consent_text,
        actor=requester,
        subject_ref=payload.subject_ref,
        subject_ip=payload.subject_ip,
        subject_user_agent=payload.subject_user_agent,
    )
    return ConsentResponse(
        phone_number=event.phone_number.value,
        status="granted",
        occurred_at=event.occurred_at,
    )


@router.delete(
    "/{phone_number}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": ErrorResponse},
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse},
    },
    summary="Revoke consent (takes effect immediately; cancels pending messages)",
)
def revoke_consent(phone_number: str, requester: Requester, components: Components) -> None:
    components.revoke_consent_use_case().execute(phone=phone_number, actor=requester)
