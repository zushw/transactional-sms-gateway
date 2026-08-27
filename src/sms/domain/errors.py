"""Typed domain errors.

Every error carries a stable ``code`` (used verbatim in the API error contract) and optional
``details``. Mapping to HTTP status codes happens exclusively in the HTTP adapter.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar


class DomainError(Exception):
    """Base class for all domain errors."""

    code: ClassVar[str] = "domain_error"

    def __init__(self, message: str, details: Mapping[str, object] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details: dict[str, object] = dict(details or {})


class InvalidPhoneNumberError(DomainError):
    code = "invalid_phone_number"


class InvalidMessageBodyError(DomainError):
    code = "invalid_message_body"


class InvalidTimezoneError(DomainError):
    code = "invalid_timezone"


class InvalidIdempotencyKeyError(DomainError):
    code = "invalid_idempotency_key"


class DuplicateIdempotencyKeyError(DomainError):
    """The idempotency key was already used with a *different* payload (D-007). Reuse with the
    same payload is a legitimate replay and never reaches this error."""

    code = "idempotency_key_reuse"


class RecipientTimezoneRequiredError(DomainError):
    """Non-urgent messages require the recipient timezone for the quiet-hours check."""

    code = "recipient_timezone_required"


class UnknownFromNumberError(DomainError):
    """The requested sender number is not one of the configured 10DLC numbers."""

    code = "unknown_from_number"


class UnsupportedDestinationCountryError(DomainError):
    """The destination is a valid number in a country this gateway does not serve."""

    code = "unsupported_destination_country"


class ConsentRequiredError(DomainError):
    """No consent was ever registered for the destination number (see D-003)."""

    code = "consent_required"


class ConsentRevokedError(DomainError):
    """The destination number revoked consent (STOP or API revocation)."""

    code = "consent_revoked"


class VerificationRateLimitedError(DomainError):
    """The destination has had too many verification codes in the window.

    Distinct from VerificationUnavailableError on purpose: this one means "wait", the other
    means "retry". The caller maps refusals by code, so collapsing them would have it back off
    for ten minutes over a Redis blip.
    """

    code = "verification_rate_limited"


class VerificationUnavailableError(DomainError):
    """The ceiling could not be counted, so the send is refused rather than allowed.

    Failing closed is the deliberate half of this design: an in-memory fallback starts empty on
    every outage and is per process, so it would hand out a fresh budget exactly when nothing is
    watching, while reading like a limit. The cost is real and accepted — a Redis outage stops
    phone signup — which is why the refusal is measured (D-032).
    """

    code = "verification_unavailable"


class InvalidStateTransitionError(DomainError):
    """Raised when *our own code* drives an impossible transition (programmer error).

    Provider-driven (webhook) transitions never raise: out-of-order or duplicate delivery
    reports are expected and are ignored + recorded instead (see ``Message.apply_provider_status``).
    """

    code = "invalid_state_transition"


class ProviderError(DomainError):
    """Base class for failures reported by the SMS provider port."""

    code = "provider_error"


class TransientProviderError(ProviderError):
    """Retryable failure: HTTP 5xx, timeout or 429 from the provider."""

    code = "transient_provider_error"


class PermanentProviderError(ProviderError):
    """Non-retryable failure: carrier rejection, invalid number, blocked content, etc."""

    code = "permanent_provider_error"

    def __init__(
        self,
        message: str,
        *,
        provider_error_code: str,
        details: Mapping[str, object] | None = None,
        recipient_opted_out: bool = False,
    ) -> None:
        super().__init__(message, details)
        self.provider_error_code = provider_error_code
        # Provider-neutral signal that the send was refused because the destination revoked
        # consent (AWS ConflictException/DESTINATION_PHONE_NUMBER_OPTED_OUT, Twilio 21610).
        # The application layer branches on this, never on the raw code, so no provider
        # dialect reaches a use case (D-025).
        self.recipient_opted_out = recipient_opted_out
