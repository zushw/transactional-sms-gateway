"""Revoke consent for a destination number.

Revocation takes effect immediately: besides appending the revocation event, every message
still waiting to be sent to that number (held or queued) is canceled in the same transaction.
Messages already handed to the provider are past the point of no return and keep their state.
"""

from __future__ import annotations

import uuid

import structlog

from sms.domain.model.consent import ConsentChannel, ConsentEvent, ConsentKind, ConsentStatus
from sms.domain.model.phone import PhoneNumber
from sms.domain.ports.clock import Clock
from sms.domain.ports.uow import UnitOfWork

_logger = structlog.get_logger(__name__)

# Upper bound of pending messages canceled per revocation. Far above anything a single
# destination number can accumulate; a value this large exists only to keep the
# transaction bounded.
CANCEL_BATCH_SIZE = 1000


class RevokeConsent:
    def __init__(self, uow: UnitOfWork, clock: Clock) -> None:
        self._uow = uow
        self._clock = clock

    def execute(
        self,
        *,
        phone: str,
        actor: str,
        channel: ConsentChannel = ConsentChannel.API,
        revocation_text: str | None = None,
        skip_if_already_revoked: bool = False,
    ) -> int:
        """Returns the number of pending messages canceled by this revocation.

        ``skip_if_already_revoked`` makes the call a no-op when the trail already ends in a
        revocation. Used by provider-block revocations (D-025), where a run of refused sends
        would otherwise append one identical event per attempt; explicit revocations (API,
        inbound keyword) keep appending, because each is a real event with its own actor.
        """
        number = PhoneNumber.parse(phone)
        now = self._clock.now()
        event = ConsentEvent(
            id=uuid.uuid4(),
            phone_number=number,
            kind=ConsentKind.REVOKED,
            channel=channel,
            consent_text=revocation_text,
            actor=actor,
            occurred_at=now,
        )
        with self._uow as uow:
            if (
                skip_if_already_revoked
                and uow.consents.current_status(number) is ConsentStatus.REVOKED
            ):
                _logger.debug(
                    "consent_revocation_skipped",
                    phone=number.value,  # masked by the logging processor
                    channel=channel.value,
                    actor=actor,
                )
                return 0
            uow.consents.append(event)
            pending = uow.messages.list_pending_for(number, limit=CANCEL_BATCH_SIZE)
            for message in pending:
                message.cancel(now)
                uow.messages.save(message)
            uow.commit()

        _logger.info(
            "consent_revoked",
            phone=number.value,  # masked by the logging processor
            channel=channel.value,
            actor=actor,
            canceled_messages=len(pending),
        )
        return len(pending)
