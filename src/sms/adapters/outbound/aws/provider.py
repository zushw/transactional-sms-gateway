"""AWS End User Messaging implementation of the SmsProvider port.

Two things differ from the Twilio adapter and both are deliberate:

1. **The SDK's own retry is switched off** (``total_max_attempts=1``, which *includes* the
   first attempt). Botocore's standard mode retries read timeouts and HTTP 500 inside a single
   ``send()`` call, which would duplicate an SMS invisibly to the crash guard (D-006) and
   multiply with the worker's retry budget. Retry policy lives in the worker task, as the port
   documents.
2. **Classification never looks at the HTTP status.** ``ThrottlingException`` and
   ``ServiceQuotaExceededException`` are HTTP 400 here, so the Twilio heuristic (>=500 or 429)
   would classify them permanently wrong. The criterion is the modeled error code plus its
   ``Reason`` member.

``send_text_message`` has no idempotency token, so a read timeout is genuinely ambiguous: the
message may or may not have been accepted. It is classified transient (retry, accepting the
duplicate risk) for the same reason D-012 gives on the Twilio side — a late OTP is worse than
a duplicated one.
"""

from __future__ import annotations

from typing import Any

import boto3
import structlog
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, ParamValidationError

from sms.domain.errors import PermanentProviderError, TransientProviderError
from sms.domain.model.body import MessageBody
from sms.domain.model.phone import PhoneNumber
from sms.domain.ports.provider import ProviderSendResult

_logger = structlog.get_logger(__name__)

_SERVICE_NAME = "pinpoint-sms-voice-v2"

# Retryable regardless of Reason.
_TRANSIENT_CODES = frozenset({"ThrottlingException", "InternalServerException"})

# ConflictException reasons that mean "not ready yet" rather than "will never work".
_TRANSIENT_CONFLICT_REASONS = frozenset({"RESOURCE_NOT_ACTIVE"})

# The destination is on the opt-out list associated with the sending number: AWS refuses the
# send before it reaches the carrier. Functional analogue of Twilio's 21610 (D-018).
_OPTED_OUT_CONFLICT_REASON = "DESTINATION_PHONE_NUMBER_OPTED_OUT"

# Reason fragment marking a quota that resets on its own (daily caps) as opposed to the
# monthly spend limit, which needs a human to raise it.
_DAILY_QUOTA_MARKER = "DAILY"

# The seven exceptions SendTextMessage models. Anything outside this set did not come back as
# a modeled shape, so the HTTP status becomes the only usable signal (see below).
_MODELED_ERROR_CODES = frozenset(
    {
        "AccessDeniedException",
        "ConflictException",
        "InternalServerException",
        "ResourceNotFoundException",
        "ServiceQuotaExceededException",
        "ThrottlingException",
        "ValidationException",
    }
)

_SERVER_ERROR_STATUS = 500


class AwsSmsProvider:
    def __init__(
        self,
        *,
        region_name: str,
        configuration_set_name: str,
        timeout_seconds: float,
        origination_identities: dict[str, str] | None = None,
        client: Any | None = None,
    ) -> None:
        self.client_config = Config(
            # 1 = the initial attempt and no retries. `max_attempts` would EXCLUDE the
            # initial attempt; `total_max_attempts` includes it and takes precedence.
            retries={"mode": "standard", "total_max_attempts": 1},
            connect_timeout=timeout_seconds,
            read_timeout=timeout_seconds,
        )
        self._client = client or boto3.client(
            _SERVICE_NAME,
            region_name=region_name,
            config=self.client_config,
        )
        self._configuration_set_name = configuration_set_name
        # Optional E.164 → PhoneNumberId/ARN overrides. OriginationIdentity also accepts the
        # E.164 number itself, which is the default when no override is configured.
        self._origination_identities = dict(origination_identities or {})

    def send(
        self, *, to: PhoneNumber, from_number: PhoneNumber, body: MessageBody
    ) -> ProviderSendResult:
        origination = self._origination_identities.get(from_number.value, from_number.value)
        try:
            response = self._client.send_text_message(
                DestinationPhoneNumber=to.value,
                OriginationIdentity=origination,
                MessageBody=body.value,
                MessageType="TRANSACTIONAL",
                # Without a configuration set no delivery event is emitted at all and the
                # message would stay 'sent' forever.
                ConfigurationSetName=self._configuration_set_name,
            )
        except ClientError as exc:
            raise classify_client_error(exc) from exc
        except ParamValidationError as exc:
            # We built an invalid request: retrying cannot help.
            raise PermanentProviderError(
                f"Invalid request to AWS End User Messaging: {exc}",
                provider_error_code="ParamValidationError",
            ) from exc
        except BotoCoreError as exc:
            # Connect/read timeout, endpoint resolution, connection reset. A read timeout may
            # have been accepted upstream — retried anyway (see module docstring, D-012).
            raise TransientProviderError(f"Network error calling AWS: {exc}") from exc

        message_id = response.get("MessageId")
        if not message_id:
            raise TransientProviderError("AWS accepted the request but returned no MessageId")
        return ProviderSendResult(provider_sid=str(message_id))


def error_code_and_reason(exc: ClientError) -> tuple[str, str | None]:
    """Extract the modeled error code and its ``Reason`` member, if any."""
    response: dict[str, Any] = getattr(exc, "response", None) or {}
    error: dict[str, Any] = response.get("Error") or {}
    code = str(error.get("Code") or "UnknownError")
    raw_reason = response.get("Reason") or error.get("Reason")
    return code, str(raw_reason) if raw_reason else None


def _is_unmodeled_server_error(exc: ClientError, code: str) -> bool:
    """True for a 5xx that did not arrive as one of the modeled exception shapes.

    The status is deliberately *not* part of the normal classification (``ThrottlingException``
    is HTTP 400 here, so the Twilio heuristic would be wrong) — it is only the last-resort
    signal for a response botocore could not map to a modeled error.
    """
    if code in _MODELED_ERROR_CODES:
        return False
    metadata = (getattr(exc, "response", None) or {}).get("ResponseMetadata") or {}
    status = metadata.get("HTTPStatusCode")
    return isinstance(status, int) and status >= _SERVER_ERROR_STATUS


def classify_client_error(exc: ClientError) -> TransientProviderError | PermanentProviderError:
    """Map a modeled AWS error onto the port's transient/permanent taxonomy."""
    code, reason = error_code_and_reason(exc)
    provider_error_code = f"{code}/{reason}" if reason else code
    message = f"AWS {provider_error_code}"

    if code in _TRANSIENT_CODES:
        return TransientProviderError(message, {"aws_code": code, "aws_reason": reason})
    if code == "ConflictException" and reason in _TRANSIENT_CONFLICT_REASONS:
        return TransientProviderError(message, {"aws_code": code, "aws_reason": reason})
    if code == "ServiceQuotaExceededException" and reason and _DAILY_QUOTA_MARKER in reason:
        # Daily destination caps reset on their own; the monthly spend limit does not.
        return TransientProviderError(message, {"aws_code": code, "aws_reason": reason})

    if _is_unmodeled_server_error(exc, code):
        # Not every 5xx comes back as the modeled InternalServerException: for a response
        # botocore cannot map to a modeled shape it falls back to Error.Code = the HTTP
        # status ("503"). Without this branch such a response would be permanent and the
        # message would fail with no retry at all — the SDK's own retry is switched off.
        return TransientProviderError(message, {"aws_code": code, "aws_reason": reason})

    if code == "ServiceQuotaExceededException":
        # Almost certainly the monthly spend limit: retrying is useless until someone raises
        # it, so this must be loud rather than silently burning the retry budget.
        _logger.error("aws_quota_exhausted", aws_code=code, aws_reason=reason)
    return PermanentProviderError(
        message,
        provider_error_code=provider_error_code,
        details={"aws_code": code, "aws_reason": reason},
        recipient_opted_out=(code == "ConflictException" and reason == _OPTED_OUT_CONFLICT_REASON),
    )
