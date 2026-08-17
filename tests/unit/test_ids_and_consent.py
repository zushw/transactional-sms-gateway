import uuid
from datetime import UTC, datetime

import pytest

from sms.domain.errors import InvalidIdempotencyKeyError
from sms.domain.model.consent import (
    ConsentChannel,
    ConsentEvent,
    ConsentKind,
    InvalidConsentEventError,
)
from sms.domain.model.ids import IdempotencyKey
from sms.domain.model.phone import PhoneNumber

NOW = datetime(2026, 8, 13, 15, 0, tzinfo=UTC)
PHONE = PhoneNumber("+14155552671")


class TestIdempotencyKey:
    def test_accepts_up_to_255_chars(self) -> None:
        assert IdempotencyKey("k" * 255).value == "k" * 255

    @pytest.mark.parametrize("raw", ["", " padded ", "k" * 256])
    def test_rejects_empty_padded_or_oversized(self, raw: str) -> None:
        with pytest.raises(InvalidIdempotencyKeyError):
            IdempotencyKey(raw)


class TestConsentEvent:
    def _event(self, **overrides: object) -> ConsentEvent:
        defaults: dict[str, object] = {
            "id": uuid.uuid4(),
            "phone_number": PHONE,
            "kind": ConsentKind.GRANTED,
            "channel": ConsentChannel.API,
            "consent_text": "I agree to receive OTP codes",
            "actor": "billing-service",
            "occurred_at": NOW,
        }
        defaults.update(overrides)
        return ConsentEvent(**defaults)  # type: ignore[arg-type]  # kwargs built dynamically for test brevity

    def test_valid_grant(self) -> None:
        assert self._event().kind is ConsentKind.GRANTED

    def test_grant_without_consent_text_is_rejected(self) -> None:
        with pytest.raises(InvalidConsentEventError):
            self._event(consent_text=None)

    def test_revocation_does_not_require_text(self) -> None:
        event = self._event(kind=ConsentKind.REVOKED, consent_text=None)
        assert event.kind is ConsentKind.REVOKED

    def test_naive_timestamp_is_rejected(self) -> None:
        with pytest.raises(InvalidConsentEventError):
            self._event(occurred_at=datetime(2026, 8, 13, 15, 0))  # noqa: DTZ001 — naive on purpose

    def test_empty_actor_is_rejected(self) -> None:
        with pytest.raises(InvalidConsentEventError):
            self._event(actor="  ")
