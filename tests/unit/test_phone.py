import pytest

from sms.domain.errors import InvalidPhoneNumberError
from sms.domain.model.phone import PhoneNumber


@pytest.mark.parametrize(
    "raw",
    [
        "+14155552671",
        "4155552671",
        "(415) 555-2671",
        "415-555-2671",
        "+1 415 555 2671",
        "1-415-555-2671",
    ],
)
def test_parse_normalizes_common_us_formats_to_e164(raw: str) -> None:
    assert PhoneNumber.parse(raw).value == "+14155552671"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "abc",
        "+1415555",  # too short
        "+141555526712345",  # too long
        "+11235552671",  # area code cannot start with 1
    ],
)
def test_parse_rejects_invalid_numbers(raw: str) -> None:
    with pytest.raises(InvalidPhoneNumberError):
        PhoneNumber.parse(raw)


def test_parse_accepts_any_valid_international_number() -> None:
    """The value object answers "is this a phone number?", not "do we serve this country?".
    The second question belongs to SendMessage, which owns the scope and the cost — and
    keeping it here would make a foreign delivery report impossible to parse."""
    assert PhoneNumber.parse("+55 11 91234-5678").value == "+5511912345678"
    assert PhoneNumber.parse("+447911123456").country_code == 44


def test_country_code_is_exposed_for_policy_decisions() -> None:
    assert PhoneNumber("+14155552671").country_code == 1
    assert PhoneNumber("+5511912345678").country_code == 55


def test_direct_construction_requires_normalized_e164() -> None:
    with pytest.raises(InvalidPhoneNumberError):
        PhoneNumber("(415) 555-2671")


def test_direct_construction_accepts_normalized_value() -> None:
    assert PhoneNumber("+14155552671").value == "+14155552671"


def test_masked_hides_all_but_last_four_digits() -> None:
    assert PhoneNumber("+14155552671").masked == "+1******2671"


def test_masked_keeps_the_real_country_code() -> None:
    # A hardcoded '+1' prefix would mislabel every Brazilian number in the logs.
    assert PhoneNumber("+5511912345678").masked == "+55******5678"
