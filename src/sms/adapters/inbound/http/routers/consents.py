"""Consent endpoints: grant and revoke, both appended to the auditable trail."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, status
from pydantic import BaseModel, ConfigDict, Field

from sms.adapters.inbound.http.deps import Components, Requester
from sms.adapters.inbound.http.schemas import ErrorResponse

router = APIRouter(prefix="/v1/consents", tags=["consents"])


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
    # Opaque to this gateway: stored and returned, never parsed. That is what lets it serve
    # several callers without adopting any one of their identity models.
    subject_ref: str | None = Field(
        default=None,
        max_length=128,
        description="Who consented, in the caller's own namespace (e.g. `user:12345`). "
        "Opaque here. Omit it when there is no subject to name — consent granted by an SMS "
        "keyword has none.",
    )
    subject_ip: str | None = Field(
        default=None,
        max_length=45,
        description="Address the acceptance came from. **One** address, not an "
        "`X-Forwarded-For` chain: the limit is the longest textual IPv6 form, so a chain is "
        "rejected. Send the resolved client address.",
    )
    subject_user_agent: str | None = Field(
        default=None,
        max_length=512,
        description="User-agent of the browser that displayed the checkbox. Stored whole; "
        "the limit exists so a caller is told it sent too much rather than having the value "
        "silently cut.",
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
