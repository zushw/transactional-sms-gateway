"""Consent endpoints: grant and revoke, both appended to the auditable trail."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from sms.adapters.inbound.http.deps import Components, Requester
from sms.adapters.inbound.http.schemas import ErrorResponse

router = APIRouter(prefix="/v1/consents", tags=["consents"])

# Widths of the three subject columns (migration 0004), declared once so the schema and the
# table cannot drift apart. 128 for an opaque caller-side reference; 45 for the longest textual
# IPv6 address, including the IPv4-mapped form.
SubjectRef = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
SubjectIp = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=45)]
# The column itself is unbounded Text: a truncated user-agent is corrupted evidence, so the
# value is stored whole. This cap is not a functional limit — it sits far above any real
# user-agent — but an unbounded field writing into a table that is never purged needs a ceiling.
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
    # Opaque to this gateway: stored, never parsed. That is what lets it serve several callers
    # without adopting any one of their identity models.
    #
    # All three strip surrounding whitespace and reject the empty result. Without that, "" and
    # "   " persist as non-NULL and "no subject" ends up with two representations, so the query
    # that looks for events carrying a subject reports ones that do not.
    subject_ref: SubjectRef | None = Field(
        default=None,
        description="Who consented, in the caller's own namespace (e.g. `user:12345`). "
        "Opaque here. Omit it when there is no subject to name — consent granted by an SMS "
        "keyword has none.",
    )
    subject_ip: SubjectIp | None = Field(
        default=None,
        description="Address the acceptance came from. **One** address, not an "
        "`X-Forwarded-For` chain. Send the resolved client address.",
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
