"""Settings validation: fail fast at boot on inconsistent configuration."""

from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from sms.application.dispatch_message import AUTO_REPLY_REQUESTER
from sms.config.metrics import metrics_config
from sms.config.settings import RESERVED_REQUESTER_PREFIX, Settings
from sms.domain.model.body import MessageBody

VERIFICATION_TEMPLATE = (
    "{code} is your Acme verification code. It expires in {minute"
    "s} minutes. Do not share it. Reply STOP to opt out."
)


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        # Keep the test hermetic: never read a developer's local .env file.
        "_env_file": None,
        "database_url": "postgresql+psycopg://x:x@localhost:5432/x",
        "redis_url": "redis://localhost:6379/0",
        "api_keys": {"svc": "key"},
        "from_numbers": ["+14155552672"],
        "default_from_number": "+14155552672",
        "price_per_segment_usd": Decimal("0.0079"),
        "verification_template": VERIFICATION_TEMPLATE,
    }
    values.update(overrides)
    return Settings(**values)


def test_valid_settings_load() -> None:
    assert make_settings().default_mps == 4


class TestApiKeys:
    """The key map decides who the caller is, and `requester` is read, not only recorded."""

    def test_empty_key_value_rejected_because_it_authenticates_a_missing_header(self) -> None:
        # secrets.compare_digest(b"", b"") is true and the header defaults to "", so an
        # unresolved secret reference would open every route to a request with no header.
        with pytest.raises(ValidationError, match="authenticates a request"):
            make_settings(api_keys={"svc": ""})

    def test_whitespace_only_key_rejected(self) -> None:
        with pytest.raises(ValidationError, match="authenticates a request"):
            make_settings(api_keys={"svc": "   "})

    def test_empty_key_map_rejected(self) -> None:
        with pytest.raises(ValidationError, match="SMS_API_KEYS"):
            make_settings(api_keys={})

    def test_reserved_prefix_rejected_because_dispatch_reads_requester(self) -> None:
        with pytest.raises(ValidationError, match="reserved"):
            make_settings(api_keys={f"{RESERVED_REQUESTER_PREFIX}auto-reply": "key"})

    def test_auto_reply_requester_sits_under_the_reserved_prefix(self) -> None:
        # The guard reserves a prefix while the exemption is keyed on one exact constant.
        # Without this line, renaming AUTO_REPLY_REQUESTER out of the prefix would reopen the
        # hole with every other test still green.
        assert AUTO_REPLY_REQUESTER.startswith(RESERVED_REQUESTER_PREFIX)

    def test_two_services_sharing_a_key_rejected(self) -> None:
        with pytest.raises(ValidationError, match="repeats the key"):
            make_settings(api_keys={"a": "same", "b": "same"})

    def test_two_services_with_distinct_keys_accepted(self) -> None:
        settings = make_settings(api_keys={"a": "key-a", "orders-service": "key-b"})
        assert settings.api_keys["orders-service"] == "key-b"


class TestBootRefusalKeepsSecrets:
    """A refusal is printed to stdout, and stdout is collected."""

    def test_no_secret_reaches_the_validation_error(self) -> None:
        # pydantic appends the offending input to a validation error, and for BaseSettings the
        # input is the whole settings dict. Without hide_input_in_errors every boot refusal —
        # any of them, not only the key one — wrote the Twilio token and the database password
        # into the container log. The rejected variable is still named, which is the part an
        # operator needs.
        with pytest.raises(ValidationError) as caught:
            make_settings(
                api_keys={"svc": "REALKEYVALUE999", "broken": ""},
                twilio_auth_token="SUPERSECRETTOKEN123",
            )
        rendered = str(caught.value)
        assert "SUPERSECRETTOKEN123" not in rendered
        assert "REALKEYVALUE999" not in rendered
        assert "SMS_API_KEYS['broken']" in rendered


def test_default_from_number_must_be_configured() -> None:
    with pytest.raises(ValidationError, match="SMS_DEFAULT_FROM_NUMBER"):
        make_settings(default_from_number="+14155550000")


def test_from_numbers_must_be_valid_e164() -> None:
    with pytest.raises(ValidationError):
        make_settings(from_numbers=["4155552672"], default_from_number="4155552672")


def test_empty_from_numbers_rejected() -> None:
    with pytest.raises(ValidationError, match="SMS_FROM_NUMBERS"):
        make_settings(from_numbers=[])


def test_twilio_provider_requires_credentials() -> None:
    with pytest.raises(ValidationError, match="SMS_TWILIO_ACCOUNT_SID"):
        make_settings(provider="twilio")


def test_twilio_provider_with_credentials_is_accepted() -> None:
    settings = make_settings(
        provider="twilio",
        twilio_account_sid="ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
        twilio_auth_token="secret",
    )
    assert settings.provider == "twilio"


def test_enabling_a_country_without_its_price_is_rejected() -> None:
    """Silent fallback to the US price would persist every Brazilian message at ~1/4 of the
    real cost — an error that only ever surfaces as an understated ledger."""
    with pytest.raises(ValidationError, match="PRICE_PER_SEGMENT_USD_BY_COUNTRY"):
        make_settings(allowed_country_codes=[1, 55])


def test_enabling_a_country_with_its_price_is_accepted() -> None:
    settings = make_settings(
        allowed_country_codes=[1, 55],
        price_per_segment_usd_by_country={55: Decimal("0.03")},
    )
    assert settings.allowed_country_codes == [1, 55]


def test_quiet_hours_override_is_validated_at_load() -> None:
    with pytest.raises(ValidationError):
        make_settings(quiet_hours_overrides={55: {"start_hour": 22, "end_hour": 9}})


class TestMetricsConfig:
    def test_disabling_the_metrics_yields_no_configuration(self) -> None:
        """The off switch the README and the deploy checklist both document. Inverting this
        condition would leave metrics running when they were turned off and silent when they were
        turned on, and nothing else in the system would notice either way."""
        settings = make_settings(metrics_enabled=False, log_level="WARNING")
        assert metrics_config(settings) is None

    def test_the_configuration_carries_the_namespace_and_the_provider(self) -> None:
        config = metrics_config(make_settings(metrics_namespace="Custom", provider="fake"))

        assert config is not None
        assert config.namespace == "Custom"
        assert config.provider == "fake"


class TestMetricsLogLevelGuard:
    """A level above INFO drops the event before any processor runs, so it would disable the
    metrics silently — and the dead-beat alarm is defined as the *absence* of one of them, so it
    would then fire on a healthy system until whoever is on call learned to ignore it."""

    @pytest.mark.parametrize("level", ["WARNING", "warning", "ERROR", "CRITICAL"])
    def test_a_level_above_info_refuses_to_boot(self, level: str) -> None:
        with pytest.raises(ValidationError, match="SMS_METRICS_ENABLED"):
            make_settings(log_level=level)

    def test_the_error_names_the_log_level_variable_too(self) -> None:
        with pytest.raises(ValidationError, match="SMS_LOG_LEVEL"):
            make_settings(log_level="WARNING")

    @pytest.mark.parametrize("level", ["INFO", "DEBUG", "debug"])
    def test_info_and_below_are_accepted(self, level: str) -> None:
        assert make_settings(log_level=level).metrics_enabled is True

    def test_disabling_the_metrics_allows_a_quieter_log(self) -> None:
        settings = make_settings(log_level="WARNING", metrics_enabled=False)
        assert settings.metrics_enabled is False

    def test_metrics_are_enabled_by_default(self) -> None:
        """An observability feature that has to be switched on is one that will be found off
        during the incident it existed to catch."""
        assert make_settings().metrics_enabled is True
        assert make_settings().metrics_namespace == "SmsGateway"


class TestVerificationTemplate:
    """The template is the one setting whose wrong value costs money on every message."""

    def test_a_valid_template_is_accepted(self) -> None:
        assert make_settings().verification_template == VERIFICATION_TEMPLATE

    def test_a_missing_template_refuses_to_boot(self) -> None:
        with pytest.raises(ValidationError, match="SMS_VERIFICATION_TEMPLATE is required"):
            make_settings(verification_template=None)

    @pytest.mark.parametrize(
        "template",
        [
            "Your code is 123456. Expires in {minutes} minutes.",
            "{code} is your code. It expires soon.",
        ],
    )
    def test_a_missing_placeholder_refuses_to_boot(self, template: str) -> None:
        with pytest.raises(ValidationError, match="must contain"):
            make_settings(verification_template=template)

    def test_an_accented_template_refuses_to_boot(self) -> None:
        # One accent switches the encoding to UCS-2, which halves the segment and doubles the
        # cost of every code sent. This is the check that pays for itself.
        with pytest.raises(ValidationError, match="GSM-7"):
            make_settings(verification_template="{code} é seu código. Expira em {minutes} minutos.")

    def test_a_template_that_needs_two_segments_refuses_to_boot(self) -> None:
        with pytest.raises(ValidationError, match="single segment"):
            make_settings(verification_template="{code} {minutes} " + "x" * 200)

    def test_a_template_that_only_fits_the_short_expiry_refuses_to_boot(self) -> None:
        """The worst case is what is checked, not a convenient one.

        This template renders inside one segment for "10 minutes" and past it for the longest
        expiry the route admits. Validating the convenient substitution would ship it and fail
        on a Tuesday, in production, for whichever flow uses the long expiry.
        """
        # 148 puts the short substitution at 158 characters and the longest at 164: one segment
        # and two, on either side of the 160-character boundary.
        padding = "x" * 148
        template = "{code} {minutes} " + padding
        assert MessageBody(template.format(code="123456", minutes="10")).segments.segment_count == 1
        with pytest.raises(ValidationError, match="single segment"):
            make_settings(verification_template=template)


class TestVerificationLimits:
    def test_an_hourly_ceiling_below_the_short_one_refuses_to_boot(self) -> None:
        with pytest.raises(ValidationError, match="unreachable"):
            make_settings(verification_max_per_10_min=15, verification_max_per_hour=5)

    @pytest.mark.parametrize("field", ["verification_max_per_10_min", "verification_max_per_hour"])
    def test_a_ceiling_below_one_refuses_to_boot(self, field: str) -> None:
        with pytest.raises(ValidationError, match="at least 1"):
            make_settings(**{field: 0})

    def test_an_unknown_placeholder_refuses_to_boot_legibly(self) -> None:
        # A KeyError here would kill every process at boot with a bare traceback: pydantic wraps
        # ValueError into a ValidationError naming the setting, and wraps nothing else.
        with pytest.raises(ValidationError, match="placeholder this gateway does not fill"):
            make_settings(verification_template="{code} is your {brand} code, {minutes} min")

    def test_a_template_the_domain_rejects_refuses_to_boot_legibly(self) -> None:
        with pytest.raises(ValidationError, match="does not render a valid body"):
            make_settings(verification_template="{code} {minutes} " + "x" * 2000)
