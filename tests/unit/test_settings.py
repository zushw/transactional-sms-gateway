"""Settings validation: fail fast at boot on inconsistent configuration."""

from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from sms.config.settings import Settings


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
    }
    values.update(overrides)
    return Settings(**values)


def test_valid_settings_load() -> None:
    assert make_settings().default_mps == 4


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
