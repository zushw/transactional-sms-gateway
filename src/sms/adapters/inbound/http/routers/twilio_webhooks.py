"""Twilio webhooks. Signature is validated synchronously (403 + log on failure); processing
is queued so the endpoint answers 2xx fast.

URL for signature validation: Twilio signs the exact public URL it requested. Behind a proxy
or load balancer the request URL seen by the app differs, so when ``SMS_PUBLIC_BASE_URL`` is
set it replaces scheme+host (D-017); otherwise the request URL is used as-is (dev).
"""

from __future__ import annotations

import structlog
from fastapi import APIRouter, HTTPException, Request, Response, status

from sms.adapters.inbound.http.deps import Components
from sms.adapters.inbound.http.schemas import ErrorResponse
from sms.config.settings import Settings

_logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/webhooks/twilio", tags=["webhooks"])

SIGNATURE_HEADER = "X-Twilio-Signature"


def _signed_url(settings: Settings, request: Request) -> str:
    if settings.public_base_url is None:
        return str(request.url)
    base = settings.public_base_url.rstrip("/")
    query = f"?{request.url.query}" if request.url.query else ""
    return f"{base}{request.url.path}{query}"


async def _validated_form(request: Request, components: Components) -> dict[str, str]:
    form = await request.form()
    params = {key: str(value) for key, value in form.items()}
    signature = request.headers.get(SIGNATURE_HEADER, "")
    url = _signed_url(components.settings, request)
    if not components.webhook_validator.validate(url, params, signature):
        _logger.warning(
            "twilio_signature_rejected",
            path=request.url.path,
            has_signature=bool(signature),
        )
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Invalid Twilio signature")
    return params


@router.post(
    "/status",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={status.HTTP_403_FORBIDDEN: {"model": ErrorResponse}},
    summary="Delivery-report (DLR) callback from Twilio",
)
async def status_callback(request: Request, components: Components) -> Response:
    params = await _validated_form(request, components)
    components.event_queue.enqueue_status_event(params, components.clock.now())
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/inbound",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={status.HTTP_403_FORBIDDEN: {"model": ErrorResponse}},
    summary="Inbound SMS callback from Twilio (keyword processing: STOP/HELP/START)",
)
async def inbound_callback(request: Request, components: Components) -> Response:
    params = await _validated_form(request, components)
    components.event_queue.enqueue_inbound(params, components.clock.now())
    return Response(status_code=status.HTTP_204_NO_CONTENT)
