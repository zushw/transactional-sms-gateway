"""Twilio error classification (D-016): retry only 5xx/429/network; everything else is
permanent and carries the Twilio error code."""

import pytest
from twilio.base.exceptions import TwilioRestException

from sms.adapters.outbound.twilio.provider import classify_rest_exception
from sms.domain.errors import PermanentProviderError, TransientProviderError


@pytest.mark.parametrize("status", [500, 502, 503])
def test_5xx_is_transient(status: int) -> None:
    exc = TwilioRestException(status=status, uri="/Messages", msg="server error", code=20500)
    assert isinstance(classify_rest_exception(exc), TransientProviderError)


def test_429_is_transient() -> None:
    exc = TwilioRestException(status=429, uri="/Messages", msg="too many requests")
    assert isinstance(classify_rest_exception(exc), TransientProviderError)


def test_invalid_number_is_permanent_and_keeps_the_twilio_code() -> None:
    exc = TwilioRestException(
        status=400, uri="/Messages", msg="not a valid phone number", code=21211
    )
    error = classify_rest_exception(exc)
    assert isinstance(error, PermanentProviderError)
    assert error.provider_error_code == "21211"


def test_carrier_block_is_permanent() -> None:
    exc = TwilioRestException(status=400, uri="/Messages", msg="blocked by recipient", code=21610)
    error = classify_rest_exception(exc)
    assert isinstance(error, PermanentProviderError)
    assert error.provider_error_code == "21610"


def test_4xx_without_twilio_code_falls_back_to_http_status() -> None:
    exc = TwilioRestException(status=401, uri="/Messages", msg="authentication failed")
    error = classify_rest_exception(exc)
    assert isinstance(error, PermanentProviderError)
    assert error.provider_error_code == "http_401"


def test_unsubscribed_recipient_sets_the_neutral_signal() -> None:
    """21610 is the carrier-side block after a genuine STOP (D-019). It is the only signal we
    get when the inbound webhook missed the STOP itself, so it must reach the use case as a
    provider-neutral flag (D-025)."""
    exc = TwilioRestException(status=400, uri="/Messages", msg="unsubscribed", code=21610)
    error = classify_rest_exception(exc)
    assert isinstance(error, PermanentProviderError)
    assert error.recipient_opted_out is True


def test_other_permanent_errors_do_not_signal_opt_out() -> None:
    exc = TwilioRestException(status=400, uri="/Messages", msg="invalid number", code=21211)
    error = classify_rest_exception(exc)
    assert isinstance(error, PermanentProviderError)
    assert error.recipient_opted_out is False
