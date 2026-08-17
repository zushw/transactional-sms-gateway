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
                }
            ]
        },
    )

    phone_number: str = Field(description="Destination number; normalized to E.164")
    consent_text: str = Field(
        min_length=1,
        description="Exact text shown to the end user at opt-in (kept for audit)",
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
