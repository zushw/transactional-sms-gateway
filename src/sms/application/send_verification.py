"""Send a one-time code to a number that has not consented yet, and could not have.

The number was typed into a form seconds ago, so requiring registered consent makes the message
impossible to send. Registering consent from an anonymous form to get past the gate would
fabricate a record nobody gave (D-032).

The exemption is safe only because **this** use case composes the body, from a template the
gateway owns. A flag on the ordinary send endpoint would have let any caller mail any text past
the consent gate by setting a boolean; here the exemption is bound to a message this side wrote.

It does not send by itself. Composition done, it hands the request to SendMessage, which stays
the single owner of the accept path: idempotent replay, the country gate, quiet hours, pricing,
persistence and enqueueing. Duplicating that ordering here is exactly how the invariants in
D-013 (an idempotent replay wins over the consent gate) drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass

import structlog

from sms.application.send_message import AcceptResult, SendMessage, SendMessageCommand
from sms.domain.errors import (
    VerificationRateLimitedError,
    VerificationUnavailableError,
)
from sms.domain.model.ids import IdempotencyKey
from sms.domain.model.message import MessagePurpose
from sms.domain.model.phone import PhoneNumber
from sms.domain.ports.rate_limiter import VerificationThrottle
from sms.domain.ports.uow import UnitOfWork

_logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class SendVerificationCommand:
    to: str
    code: str
    expires_in_minutes: int
    from_number: str | None
    idempotency_key: str
    requester: str


class SendVerification:
    def __init__(
        self,
        uow: UnitOfWork,
        send_message: SendMessage,
        throttle: VerificationThrottle,
        template: str,
    ) -> None:
        self._uow = uow
        self._send_message = send_message
        self._throttle = throttle
        self._template = template

    def execute(self, command: SendVerificationCommand) -> AcceptResult:
        # Parsed here so a malformed number is rejected before it can consume a slot. The
        # destination-country gate still runs inside SendMessage, after the ceiling, so a send
        # to a country this gateway does not serve does spend one — harmless, since that
        # destination is unreachable either way, and duplicating the gate here to avoid it
        # would put the ordering invariants in two places.
        number = PhoneNumber.parse(command.to)
        body = self._template.format(code=command.code, minutes=command.expires_in_minutes)
        send = SendMessageCommand(
            to=command.to,
            body=body,
            # A code is worthless after the quiet-hours window reopens, and the rule allows
            # exactly this: a one-time passcode, and nothing else, may cross the window.
            urgent=True,
            recipient_timezone=None,
            from_number=command.from_number,
            idempotency_key=command.idempotency_key,
            requester=command.requester,
            purpose=MessagePurpose.VERIFICATION,
        )

        # A retry of a request already accepted must not cost a slot. The caller retries on a
        # network failure with the same key, so charging the ceiling for each attempt would let
        # a flaky connection lock a person out of signing up — and a replay is a read of a
        # decision already taken, not a new send (D-013).
        consumed = False
        if not self._is_replay(command.idempotency_key):
            try:
                decision = self._throttle.try_consume(number)
            except VerificationUnavailableError:
                # Refusing without saying so would make a Redis outage look like a quiet drop in
                # signups. Failing closed is only defensible while the closure is visible, so
                # this event exists to be alarmed on, not to be read after the fact.
                _logger.error(
                    "verification_unavailable",
                    to=number.value,  # masked by the logging processor
                    requester=command.requester,
                )
                raise
            if not decision.allowed:
                _logger.warning(
                    "verification_rate_limited",
                    to=number.value,  # masked by the logging processor
                    requester=command.requester,
                    retry_after_seconds=decision.retry_after_seconds,
                )
                raise VerificationRateLimitedError(
                    "Too many verification codes for this destination",
                    {"retry_after_seconds": decision.retry_after_seconds},
                )
            consumed = True

        try:
            result = self._send_message.execute(send)
        except Exception:
            # The ceiling was taken before the accept path ran, so a refusal there — an unknown
            # sender number, a revocation, a country not served — would otherwise spend a real
            # person's budget on a mistake that was never their own. A caller with one typo in
            # from_number could lock a user out of signing up for ten minutes.
            self._release_if_consumed(consumed, number)
            raise

        if consumed and not result.created:
            # It was a replay after all: two concurrent requests under the same key both passed
            # the replay check, and only one of them created anything. The other gives its slot
            # back rather than charging twice for one message.
            self._throttle.release(number)

        _logger.info(
            "verification_accepted",
            message_id=str(result.message.id),
            to=result.message.to.value,  # masked by the logging processor
            requester=command.requester,
            created=result.created,
        )
        return result

    def _is_replay(self, idempotency_key: str) -> bool:
        with self._uow as uow:
            return uow.messages.get_by_idempotency_key(IdempotencyKey(idempotency_key)) is not None

    def _release_if_consumed(self, consumed: bool, number: PhoneNumber) -> None:
        if consumed:
            self._throttle.release(number)
