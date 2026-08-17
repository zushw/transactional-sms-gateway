"""Smoke test of the real TwilioSmsProvider — the one code path the automated suite cannot
cover (no network in tests): real authentication, the actual HTTP request with explicit
timeout, SID parsing on success and error classification against genuine API responses.

Two modes (see docs/decisions.md D-019):

**Legacy mode (default)** — Twilio Test Credentials + magic numbers: free, nothing is sent.
Only works on accounts that still have Test Credentials; accounts created on the new console
(OneConsole) no longer get them — confirmed by Twilio support.

    SMS_TWILIO_TEST_ACCOUNT_SID=ACxxxxxxxx...
    SMS_TWILIO_TEST_AUTH_TOKEN=xxxxxxxx
    make smoke-twilio

**Live mode (``--live``)** — sends ONE real message through the adapter. Real cost, real
delivery — this is deliberate: it is the deploy-time happy-path smoke from the checklist,
run when the production account has an active number (OneConsole accounts reach deploy with
no cheaper option).

    SMS_TWILIO_ACCOUNT_SID / SMS_TWILIO_AUTH_TOKEN  (live credentials)
    SMS_SMOKE_FROM=+1...   (number owned by the account)
    SMS_SMOKE_TO=+1...     (owned or verified destination)
    make smoke-twilio-live

Exit code 0 = every scenario behaved as expected.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass

import structlog

# python-dotenv is a guaranteed dependency of pydantic-settings (which already reads .env in the
# application); here we load the same .env to pick up the test credentials.
from dotenv import dotenv_values

from sms.adapters.outbound.twilio.provider import TwilioSmsProvider
from sms.config.logging import configure_logging
from sms.domain.errors import PermanentProviderError
from sms.domain.model.body import MessageBody
from sms.domain.model.phone import PhoneNumber

_logger = structlog.get_logger("twilio_smoke")

# Magic numbers from https://www.twilio.com/docs/iam/test-credentials
VALID_FROM = "+15005550006"  # passes all validation
INVALID_FROM = "+15005550001"  # -> 21212
INVALID_TO = "+15005550001"  # -> 21211
BLOCKED_TO = "+15005550004"  # -> 21610 (the post-STOP carrier block we handle in dispatch)
ROUTABLE_TO = "+14155552671"  # any ordinary valid number: simulated success


@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    from_number: str
    to: str
    # None = expect success (SM… SID); otherwise the PermanentProviderError code expected.
    expect_error_code: str | None


SCENARIOS = (
    Scenario("send_accepted", VALID_FROM, ROUTABLE_TO, None),
    Scenario("invalid_destination_21211", VALID_FROM, INVALID_TO, "21211"),
    Scenario("blocked_after_stop_21610", VALID_FROM, BLOCKED_TO, "21610"),
    Scenario("invalid_sender_21212", INVALID_FROM, ROUTABLE_TO, "21212"),
)


def run_scenario(provider: TwilioSmsProvider, scenario: Scenario) -> bool:
    try:
        result = provider.send(
            to=PhoneNumber(scenario.to),
            from_number=PhoneNumber(scenario.from_number),
            body=MessageBody("Twilio smoke test (test credentials, never delivered)"),
        )
    except PermanentProviderError as exc:
        passed = exc.provider_error_code == scenario.expect_error_code
        _logger.info(
            "scenario_result",
            scenario=scenario.name,
            passed=passed,
            expected_error_code=scenario.expect_error_code,
            actual_error_code=exc.provider_error_code,
        )
        return passed
    passed = scenario.expect_error_code is None and result.provider_sid.startswith("SM")
    _logger.info(
        "scenario_result",
        scenario=scenario.name,
        passed=passed,
        expected_error_code=scenario.expect_error_code,
        provider_sid=result.provider_sid,
    )
    return passed


def run_live_send(setting: Callable[[str], str | None]) -> int:
    """Live mode: one real send through the adapter. Costs money and delivers for real."""
    account_sid = setting("SMS_TWILIO_ACCOUNT_SID")
    auth_token = setting("SMS_TWILIO_AUTH_TOKEN")
    from_number = setting("SMS_SMOKE_FROM")
    to = setting("SMS_SMOKE_TO")
    if not account_sid or not auth_token or not from_number or not to:
        _logger.error(
            "missing_live_settings",
            hint="Set SMS_TWILIO_ACCOUNT_SID, SMS_TWILIO_AUTH_TOKEN, "
            "SMS_SMOKE_FROM and SMS_SMOKE_TO",
        )
        return 2
    provider = TwilioSmsProvider(
        account_sid=account_sid, auth_token=auth_token, timeout_seconds=10.0
    )
    result = provider.send(
        to=PhoneNumber.parse(to),
        from_number=PhoneNumber.parse(from_number),
        body=MessageBody("SMS gateway live smoke test"),
    )
    passed = result.provider_sid.startswith("SM")
    _logger.info("live_smoke_result", passed=passed, provider_sid=result.provider_sid)
    return 0 if passed else 1


def main() -> int:
    configure_logging("INFO")
    env_file = dotenv_values(".env")

    def setting(name: str) -> str | None:
        return os.environ.get(name) or env_file.get(name)

    # TransientProviderError (network trouble) is deliberately not caught in either mode: it
    # should surface loudly with a traceback — the point of a smoke test is a clear verdict.
    if "--live" in sys.argv:
        return run_live_send(setting)

    account_sid = setting("SMS_TWILIO_TEST_ACCOUNT_SID")
    auth_token = setting("SMS_TWILIO_TEST_AUTH_TOKEN")
    if not account_sid or not auth_token:
        _logger.error(
            "missing_test_credentials",
            hint="Test Credentials do not exist on OneConsole accounts (D-019); "
            "use `make smoke-twilio-live` on an upgraded account instead",
        )
        return 2

    provider = TwilioSmsProvider(
        account_sid=account_sid, auth_token=auth_token, timeout_seconds=10.0
    )
    results = [run_scenario(provider, scenario) for scenario in SCENARIOS]
    passed = sum(results)
    _logger.info("smoke_summary", passed=passed, total=len(SCENARIOS))
    return 0 if passed == len(SCENARIOS) else 1


if __name__ == "__main__":
    sys.exit(main())
