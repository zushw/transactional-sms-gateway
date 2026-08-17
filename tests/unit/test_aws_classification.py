"""Error classification of the AWS adapter (the AWS counterpart of D-016).

The point these tests defend: on this API the HTTP status is useless as a signal —
``ThrottlingException`` (retryable) and ``ValidationException`` (not) are both HTTP 400. The
decision must come from the modeled error code and its ``Reason``.
"""

import pytest
from botocore.exceptions import ClientError

from sms.adapters.outbound.aws.provider import classify_client_error
from sms.domain.errors import PermanentProviderError, TransientProviderError


def _client_error(code: str, reason: str | None = None, status: int = 400) -> ClientError:
    error: dict[str, object] = {"Code": code, "Message": f"{code} happened"}
    response: dict[str, object] = {
        "Error": error,
        "ResponseMetadata": {"HTTPStatusCode": status},
    }
    if reason is not None:
        response["Reason"] = reason
    return ClientError(response, "SendTextMessage")


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("ThrottlingException", None),
        ("InternalServerException", None),
        ("ConflictException", "RESOURCE_NOT_ACTIVE"),
        ("ServiceQuotaExceededException", "DAILY_DESTINATION_CALL_LIMIT"),
    ],
)
def test_retryable_errors_are_transient(code: str, reason: str | None) -> None:
    assert isinstance(classify_client_error(_client_error(code, reason)), TransientProviderError)


def test_throttling_is_transient_despite_http_400() -> None:
    # The Twilio heuristic (>=500 or 429 -> transient) would get this exactly wrong.
    error = _client_error("ThrottlingException", status=400)
    assert isinstance(classify_client_error(error), TransientProviderError)


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("ValidationException", "INVALID_PARAMETER"),
        ("AccessDeniedException", None),
        ("ResourceNotFoundException", None),
        ("ConflictException", "DESTINATION_PHONE_NUMBER_OPTED_OUT"),
        ("ServiceQuotaExceededException", "MONTHLY_SPEND_LIMIT_REACHED_FOR_TEXT"),
    ],
)
def test_non_retryable_errors_are_permanent(code: str, reason: str | None) -> None:
    assert isinstance(classify_client_error(_client_error(code, reason)), PermanentProviderError)


def test_opted_out_recipient_is_permanent_and_keeps_the_reason() -> None:
    # The AWS analogue of Twilio's 21610: the send is refused because the number is on the
    # opt-out list. Retrying can never help, and the reason must survive for diagnostics.
    error = classify_client_error(
        _client_error("ConflictException", "DESTINATION_PHONE_NUMBER_OPTED_OUT")
    )
    assert isinstance(error, PermanentProviderError)
    assert error.provider_error_code == "ConflictException/DESTINATION_PHONE_NUMBER_OPTED_OUT"


def test_error_code_without_reason_is_persisted_alone() -> None:
    error = classify_client_error(_client_error("ResourceNotFoundException"))
    assert isinstance(error, PermanentProviderError)
    assert error.provider_error_code == "ResourceNotFoundException"


def test_persisted_error_code_fits_the_column() -> None:
    # models.MessageRow.provider_error_code is varchar(128); the longest realistic pair is the
    # monthly spend limit one.
    error = classify_client_error(
        _client_error("ServiceQuotaExceededException", "MONTHLY_SPEND_LIMIT_REACHED_FOR_TEXT")
    )
    assert isinstance(error, PermanentProviderError)
    assert len(error.provider_error_code) <= 128


def test_opted_out_recipient_sets_the_neutral_signal() -> None:
    """D-025: the application layer branches on this flag, never on the AWS reason string."""
    error = classify_client_error(
        _client_error("ConflictException", "DESTINATION_PHONE_NUMBER_OPTED_OUT")
    )
    assert isinstance(error, PermanentProviderError)
    assert error.recipient_opted_out is True


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("ConflictException", "DESTINATION_PHONE_NUMBER_NOT_VERIFIED"),
        ("ValidationException", "INVALID_PARAMETER"),
        ("AccessDeniedException", None),
    ],
)
def test_other_permanent_errors_do_not_signal_opt_out(code: str, reason: str | None) -> None:
    error = classify_client_error(_client_error(code, reason))
    assert isinstance(error, PermanentProviderError)
    assert error.recipient_opted_out is False


def test_unmodeled_5xx_is_transient() -> None:
    """Not every 5xx arrives as InternalServerException: botocore falls back to
    Error.Code = the HTTP status for a response it cannot map to a modeled shape. Treating
    that as permanent would fail the message with no retry, since the SDK's own retry is off.
    """
    error = classify_client_error(_client_error("503", status=503))
    assert isinstance(error, TransientProviderError)


def test_modeled_400_stays_permanent_even_though_status_is_ignored() -> None:
    # The 5xx fallback must not leak into the modeled path: ValidationException is permanent.
    error = classify_client_error(_client_error("ValidationException", "INVALID_PARAMETER"))
    assert isinstance(error, PermanentProviderError)
