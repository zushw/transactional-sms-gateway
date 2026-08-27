"""Message endpoints: accept a send request and poll message status."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field

from sms.adapters.inbound.http.deps import Components, Requester
from sms.adapters.inbound.http.schemas import ErrorResponse
from sms.application.send_message import SendMessageCommand
from sms.domain.model.ids import MessageId
from sms.domain.model.message import Message, MessageStatus

router = APIRouter(prefix="/v1/messages", tags=["messages"])


class SendMessageRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "to": "+14155552671",
                    "body": "Your verification code is 123456",
                    "urgent": True,
                },
                {
                    "to": "+14155552671",
                    "body": "Your order has shipped.",
                    "urgent": False,
                    "recipient_timezone": "America/Chicago",
                },
            ]
        },
    )

    to: str = Field(
        description="Destination number, normalized to E.164. Countries served are "
        "configuration; a valid number outside them is rejected with "
        "`unsupported_destination_country`."
    )
    body: str = Field(description="Message text (1-1600 chars)")
    urgent: bool = Field(
        default=False,
        description="OTP-style messages: bypasses the quiet-hours window entirely "
        "(the window itself is per country: 8:00-21:00 in the US, 9:00-22:00 and no "
        "Sundays in Brazil)",
    )
    recipient_timezone: str | None = Field(
        default=None,
        description="IANA timezone of the recipient, informed by the caller. "
        "Required when urgent=false; never inferred from the area code.",
    )
    from_number: str | None = Field(
        default=None,
        description="One of the configured sender numbers; defaults to the configured default",
    )


class SegmentsOut(BaseModel):
    encoding: str = Field(description="gsm7 or ucs2 (emoji/curly quotes force ucs2)")
    count: int


class AcceptedMessageResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "id": "8f4f1c2a-8b0e-4d5f-9d0a-0f4c9a2b7e11",
                    "status": "queued",
                    "scheduled_at": None,
                    "segments": {"encoding": "gsm7", "count": 1},
                    "estimated_cost_usd": "0.00790",
                }
            ]
        }
    )

    id: uuid.UUID
    status: MessageStatus = Field(description="queued, or held when outside quiet hours")
    scheduled_at: datetime | None = Field(description="When a held message will be released (UTC)")
    segments: SegmentsOut
    estimated_cost_usd: str


class MessageResponse(BaseModel):
    id: uuid.UUID
    status: MessageStatus
    to: str
    from_number: str
    urgent: bool
    recipient_timezone: str | None
    scheduled_at: datetime | None
    segments: SegmentsOut
    estimated_cost_usd: str
    provider_sid: str | None
    provider_error_code: str | None
    requester: str
    created_at: datetime
    sent_at: datetime | None
    finalized_at: datetime | None


_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_400_BAD_REQUEST: {"model": ErrorResponse},
    status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse},
    status.HTTP_409_CONFLICT: {"model": ErrorResponse},
    status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ErrorResponse},
}


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=AcceptedMessageResponse,
    responses={
        status.HTTP_200_OK: {
            "model": AcceptedMessageResponse,
            "description": "Idempotent replay: this Idempotency-Key was already accepted "
            "with the same payload; no new message was created.",
        },
        **_ERROR_RESPONSES,
    },
    summary="Accept a transactional SMS for asynchronous delivery",
)
def send_message(
    payload: SendMessageRequest,
    requester: Requester,
    components: Components,
    response: Response,
    idempotency_key: Annotated[
        str,
        Header(
            alias="Idempotency-Key",
            description="Caller-chosen key; reuse with a different payload is rejected",
        ),
    ],
) -> AcceptedMessageResponse:
    result = components.send_message_use_case().execute(
        SendMessageCommand(
            to=payload.to,
            body=payload.body,
            urgent=payload.urgent,
            recipient_timezone=payload.recipient_timezone,
            from_number=payload.from_number,
            idempotency_key=idempotency_key,
            requester=requester,
        )
    )
    if not result.created:
        response.status_code = status.HTTP_200_OK
    message = result.message
    return AcceptedMessageResponse(
        id=message.id.value,
        status=message.status,
        scheduled_at=message.scheduled_at,
        segments=segments_of(message),
        estimated_cost_usd=cost_of(message),
    )


@router.get(
    "/{message_id}",
    response_model=MessageResponse,
    responses={
        status.HTTP_401_UNAUTHORIZED: {"model": ErrorResponse},
        status.HTTP_404_NOT_FOUND: {"model": ErrorResponse},
    },
    summary="Get the current state of a message",
)
def get_message(
    message_id: uuid.UUID, requester: Requester, components: Components
) -> MessageResponse:
    message = components.get_message_use_case().execute(MessageId(message_id))
    if message is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Message not found")
    return MessageResponse(
        id=message.id.value,
        status=message.status,
        to=message.to.value,
        from_number=message.from_number.value,
        urgent=message.urgent,
        recipient_timezone=(
            message.recipient_timezone.value if message.recipient_timezone else None
        ),
        scheduled_at=message.scheduled_at,
        segments=segments_of(message),
        estimated_cost_usd=cost_of(message),
        provider_sid=message.provider_sid,
        provider_error_code=message.provider_error_code,
        requester=message.requester,
        created_at=message.created_at,
        sent_at=message.sent_at,
        finalized_at=message.finalized_at,
    )


def segments_of(message: Message) -> SegmentsOut:
    return SegmentsOut(encoding=message.encoding.value, count=message.segment_count)


def cost_of(message: Message) -> str:
    # Fixed 5 decimal places (the column scale), so accept-time and DB-roundtrip responses
    # render identically.
    return str(message.estimated_cost_usd.quantize(Decimal("0.00001")))
