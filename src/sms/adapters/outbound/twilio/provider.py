"""Twilio implementation of the SmsProvider port.

Error classification (retry only on transient errors):
- ``TwilioRestException`` with HTTP status >= 500 or 429 → transient (Twilio's own server-side
  timeout surfaces as a 500 with Twilio code 20500).
- Any other ``TwilioRestException`` (4xx: invalid number, carrier rejection, blocked content,
  auth) → permanent, never retried; the Twilio error code is persisted for debugging.
- Network-level failures (connect/read timeout, DNS, reset) surface from the SDK's underlying
  ``requests`` session → transient, by the explicit decision to retry timeouts
  (duplicate-risk trade-off documented in D-012).

Every request carries an explicit timeout via ``TwilioHttpClient(timeout=...)``.
"""

from __future__ import annotations

import structlog
from requests.exceptions import RequestException
from twilio.base.exceptions import TwilioRestException
from twilio.http.http_client import TwilioHttpClient
from twilio.rest import Client

from sms.domain.errors import PermanentProviderError, TransientProviderError
from sms.domain.model.body import MessageBody
from sms.domain.model.phone import PhoneNumber
from sms.domain.ports.provider import ProviderSendResult

_logger = structlog.get_logger(__name__)

_TRANSIENT_HTTP_STATUSES_START = 500
_TOO_MANY_REQUESTS = 429

# "Attempt to send to unsubscribed recipient": the carrier-side block Twilio applies after a
# genuine STOP (D-018/D-019). Permanent, and the only signal we get when the inbound webhook
# missed the STOP itself.
_UNSUBSCRIBED_RECIPIENT_CODE = 21610


class TwilioSmsProvider:
    def __init__(
        self,
        *,
        account_sid: str,
        auth_token: str,
        timeout_seconds: float,
        status_callback_url: str | None = None,
    ) -> None:
        self._client = Client(
            account_sid,
            auth_token,
            http_client=TwilioHttpClient(timeout=timeout_seconds),
        )
        self._status_callback_url = status_callback_url

    def send(
        self, *, to: PhoneNumber, from_number: PhoneNumber, body: MessageBody
    ) -> ProviderSendResult:
        try:
            message = self._client.messages.create(
                to=to.value,
                from_=from_number.value,
                body=body.value,
                status_callback=self._status_callback_url,
            )
        except TwilioRestException as exc:
            raise classify_rest_exception(exc) from exc
        except RequestException as exc:
            # Connect/read timeout, DNS failure, connection reset: we cannot know whether
            # Twilio received the request. Retried as transient on purpose (D-012).
            raise TransientProviderError(f"Network error calling Twilio: {exc}") from exc

        if message.sid is None:
            raise TransientProviderError("Twilio accepted the request but returned no SID")
        return ProviderSendResult(provider_sid=message.sid)


def classify_rest_exception(
    exc: TwilioRestException,
) -> TransientProviderError | PermanentProviderError:
    """Map a Twilio REST error onto the port's transient/permanent taxonomy."""
    if exc.status >= _TRANSIENT_HTTP_STATUSES_START or exc.status == _TOO_MANY_REQUESTS:
        return TransientProviderError(
            f"Twilio HTTP {exc.status}: {exc.msg}",
            {"status": exc.status, "twilio_code": exc.code},
        )
    return PermanentProviderError(
        f"Twilio HTTP {exc.status}: {exc.msg}",
        provider_error_code=str(exc.code) if exc.code is not None else f"http_{exc.status}",
        details={"status": exc.status},
        recipient_opted_out=exc.code == _UNSUBSCRIBED_RECIPIENT_CODE,
    )
