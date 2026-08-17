"""Phone number value object, always normalized to E.164."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

import phonenumbers

from sms.domain.errors import InvalidPhoneNumberError

# Region used to interpret input written without a country code ('(415) 555-2671'). Input in
# E.164 ('+55…') carries its own country code and ignores this hint.
_DEFAULT_PARSE_REGION = "US"

US_COUNTRY_CODE = 1
BRAZIL_COUNTRY_CODE = 55


@dataclass(frozen=True, slots=True)
class PhoneNumber:
    """Holds an E.164 string. Construct via ``parse()`` for arbitrary input; direct
    construction requires an already-normalized value.

    Deliberately *not* where "which countries do we serve" is decided. Being a valid phone
    number and being a number this gateway sends to are different questions, and the second
    belongs to the use case that spends money on it (``SendMessage``). Enforcing it here would
    also make a delivery report for a foreign destination impossible to parse.
    """

    value: str

    def __post_init__(self) -> None:
        normalized = _normalize(self.value)
        if normalized != self.value:
            raise InvalidPhoneNumberError(
                "Phone number must be E.164-normalized; use PhoneNumber.parse()",
            )

    @classmethod
    def parse(cls, raw: str) -> PhoneNumber:
        """Normalize arbitrary input ('(415) 555-2671', '+55 11 91234…') to E.164."""
        return cls(_normalize(raw))

    @property
    def country_code(self) -> int:
        """E.164 country calling code (1 for the NANP, 55 for Brazil)."""
        return _country_code_of(self.value)

    @property
    def masked(self) -> str:
        """PII-safe rendering: +1******1234, +55******7890."""
        return f"+{self.country_code}******{self.value[-4:]}"


def _normalize(raw: str) -> str:
    parsed = _parse_or_raise(raw)
    if not phonenumbers.is_valid_number(parsed):
        raise InvalidPhoneNumberError("Not a valid phone number")
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def _parse_or_raise(raw: str) -> phonenumbers.PhoneNumber:
    try:
        return phonenumbers.parse(raw, _DEFAULT_PARSE_REGION)
    except phonenumbers.NumberParseException as exc:
        raise InvalidPhoneNumberError("Not a parseable phone number") from exc


@lru_cache(maxsize=8192)
def _country_code_of(value: str) -> int:
    # Cached because ``masked`` runs on every log line carrying a number, and the country code
    # cannot be read off the string (calling codes are 1-3 digits and not self-delimiting).
    country_code = _parse_or_raise(value).country_code
    if country_code is None:
        # Unreachable for a value that passed _normalize; the library types it as optional.
        raise InvalidPhoneNumberError("Phone number has no country code", {"value": value})
    return country_code
