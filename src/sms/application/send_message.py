"""Accept a send request: validate, price, apply quiet hours, persist and enqueue.

This use case runs synchronously in the HTTP request (< 200ms p95): no provider call happens
here — delivery is the dispatch use case's job, in the worker.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal

import structlog

from sms.domain.errors import (
    ConsentRequiredError,
    ConsentRevokedError,
    DuplicateIdempotencyKeyError,
    RecipientTimezoneRequiredError,
    UnknownFromNumberError,
    UnsupportedDestinationCountryError,
)
from sms.domain.model.body import MessageBody
from sms.domain.model.consent import ConsentStatus
from sms.domain.model.ids import IdempotencyKey, MessageId
from sms.domain.model.message import Message, MessagePurpose, MessageStatus
from sms.domain.model.phone import US_COUNTRY_CODE, PhoneNumber
from sms.domain.model.quiet_hours import (
    DEFAULT_QUIET_HOURS,
    QuietHoursPolicy,
    RecipientTimezone,
    next_window_open,
)
from sms.domain.ports.clock import Clock
from sms.domain.ports.queue import SendQueue
from sms.domain.ports.uow import UnitOfWork

_logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class SendConfig:
    """Sender-number, destination-scope and pricing configuration, resolved by the
    composition root.

    Everything keyed by country uses the E.164 calling code (1 for the NANP, 55 for Brazil),
    which is what a destination number actually carries. ISO region codes would split the
    NANP into US/CA/PR for no benefit — they share both the sending rules and the price.
    """

    from_numbers: tuple[str, ...]  # E.164, already validated at boot
    default_from_number: str
    price_per_segment_usd: Decimal
    # Destinations this gateway is allowed to send to. Adding a country is an env change, not
    # a deploy: everything downstream is already country-aware.
    allowed_country_codes: frozenset[int] = frozenset({US_COUNTRY_CODE})
    quiet_hours_by_country: Mapping[int, QuietHoursPolicy] = field(default_factory=dict)
    price_per_segment_usd_by_country: Mapping[int, Decimal] = field(default_factory=dict)

    def quiet_hours_for(self, number: PhoneNumber) -> QuietHoursPolicy:
        return self.quiet_hours_by_country.get(number.country_code, DEFAULT_QUIET_HOURS)

    def price_for(self, number: PhoneNumber) -> Decimal:
        return self.price_per_segment_usd_by_country.get(
            number.country_code, self.price_per_segment_usd
        )


@dataclass(frozen=True, slots=True)
class SendMessageCommand:
    to: str
    body: str
    urgent: bool
    recipient_timezone: str | None
    from_number: str | None
    idempotency_key: str
    requester: str
    # Set by the use case that composed the body, never by a field the caller sends: it is what
    # the consent gate below branches on, so a caller able to set it would hold the key to its
    # own exemption.
    purpose: MessagePurpose = MessagePurpose.TRANSACTIONAL


@dataclass(frozen=True, slots=True)
class AcceptResult:
    message: Message
    # False = idempotent replay of a previously accepted request (HTTP 200 instead of 202).
    created: bool


class SendMessage:
    def __init__(self, uow: UnitOfWork, clock: Clock, queue: SendQueue, config: SendConfig) -> None:
        self._uow = uow
        self._clock = clock
        self._queue = queue
        self._config = config

    def execute(self, command: SendMessageCommand) -> AcceptResult:
        to = PhoneNumber.parse(command.to)
        body = MessageBody(command.body)
        idempotency_key = IdempotencyKey(command.idempotency_key)
        from_number = self._resolve_from_number(command.from_number)

        timezone = (
            RecipientTimezone(command.recipient_timezone)
            if command.recipient_timezone is not None
            else None
        )
        now = self._clock.now()
        fingerprint = _fingerprint(to, from_number, body, command.urgent, timezone)

        # Idempotent replay first: it wins even over the consent gate, because a replay is a
        # read of an already-accepted request, not a new send decision (D-013).
        existing = self._find_existing(idempotency_key)
        if existing is not None:
            return self._replay(existing, fingerprint)

        # After the replay, for the same reason the consent gate is: a replay reads an
        # already-accepted request, and narrowing the served countries later must not turn
        # those reads into 400s (D-013). Before the quiet-hours rules below, because those
        # are the *destination country's* rules: reporting a missing timezone for a country
        # we do not serve points the caller at the wrong problem.
        if to.country_code not in self._config.allowed_country_codes:
            raise UnsupportedDestinationCountryError(
                "This gateway does not send to the destination's country",
                {"country_code": to.country_code},
            )

        quiet_hours = self._config.quiet_hours_for(to)
        scheduled_at = None
        if not command.urgent:
            if timezone is None:
                raise RecipientTimezoneRequiredError(
                    "recipient_timezone is required for non-urgent messages "
                    f"(quiet-hours enforcement, {quiet_hours.start_hour}:00-"
                    f"{quiet_hours.end_hour}:00 recipient local time)"
                )
            window_opens = next_window_open(now, timezone, quiet_hours)
            if window_opens != now:
                scheduled_at = window_opens

        message = Message.create(
            id=MessageId.new(),
            to=to,
            from_number=from_number,
            body=body,
            urgent=command.urgent,
            recipient_timezone=timezone,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
            requester=command.requester,
            price_per_segment_usd=self._config.price_for(to),
            now=now,
            scheduled_at=scheduled_at,
            purpose=command.purpose,
        )
        try:
            with self._uow as uow:
                consent = uow.consents.current_status(to)
                # Revocation is checked first and exempts nobody. A verification is exempt from
                # *never having consented* — the recipient typed the number seconds ago — but a
                # STOP is absolute for the carrier, and the provider refuses the send anyway
                # (D-025 — a permanent opt-out error from the provider records the revocation in
                # the trail). The two situations look adjacent and are opposite.
                if consent is ConsentStatus.REVOKED:
                    raise ConsentRevokedError(
                        "The destination number revoked consent", {"to": to.masked}
                    )
                if consent is ConsentStatus.NONE and command.purpose is not (
                    MessagePurpose.VERIFICATION
                ):
                    raise ConsentRequiredError(
                        "No consent registered for the destination number",
                        {"to": to.masked},
                    )
                uow.messages.add(message)
                uow.commit()
        except DuplicateIdempotencyKeyError:
            # Lost the race against a concurrent request with the same key: the unique
            # constraint is the arbiter; fetch the winner and apply replay semantics.
            winner = self._find_existing(idempotency_key)
            if winner is None:
                raise
            return self._replay(winner, fingerprint)

        if message.status is MessageStatus.QUEUED:
            self._queue.enqueue_dispatch(message.id)

        _logger.info(
            "message_accepted",
            message_id=str(message.id),
            status=message.status.value,
            to=message.to.value,  # masked by the logging processor
            segments=message.segment_count,
            encoding=message.encoding.value,
            requester=message.requester,
        )
        return AcceptResult(message=message, created=True)

    def _find_existing(self, idempotency_key: IdempotencyKey) -> Message | None:
        with self._uow as uow:
            return uow.messages.get_by_idempotency_key(idempotency_key)

    def _replay(self, existing: Message, fingerprint: str) -> AcceptResult:
        if existing.request_fingerprint != fingerprint:
            raise DuplicateIdempotencyKeyError(
                "Idempotency key was already used with a different payload",
                {"message_id": str(existing.id)},
            )
        _logger.info("message_replayed", message_id=str(existing.id))
        return AcceptResult(message=existing, created=False)

    def _resolve_from_number(self, requested: str | None) -> PhoneNumber:
        if requested is None:
            return PhoneNumber(self._config.default_from_number)
        candidate = PhoneNumber.parse(requested)
        if candidate.value not in self._config.from_numbers:
            raise UnknownFromNumberError(
                "from_number is not one of the configured sender numbers",
                {"from_number": candidate.masked},
            )
        return candidate


def _fingerprint(
    to: PhoneNumber,
    from_number: PhoneNumber,
    body: MessageBody,
    urgent: bool,
    timezone: RecipientTimezone | None,
) -> str:
    """sha256 over the normalized payload: it is what tells a legitimate idempotent replay
    (same payload) from key reuse with a different payload (D-007)."""
    canonical = json.dumps(
        {
            "to": to.value,
            "from": from_number.value,
            "body": body.value,
            "urgent": urgent,
            "timezone": timezone.value if timezone is not None else None,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()
