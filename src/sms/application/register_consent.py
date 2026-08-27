"""Register (grant) consent for a destination number — the audit trail is append-only."""

from __future__ import annotations

import uuid

import structlog

from sms.domain.model.consent import ConsentChannel, ConsentEvent, ConsentKind
from sms.domain.model.phone import PhoneNumber
from sms.domain.ports.clock import Clock
from sms.domain.ports.uow import UnitOfWork

_logger = structlog.get_logger(__name__)


class RegisterConsent:
    def __init__(self, uow: UnitOfWork, clock: Clock) -> None:
        self._uow = uow
        self._clock = clock

    def execute(
        self,
        *,
        phone: str,
        consent_text: str,
        actor: str,
        channel: ConsentChannel = ConsentChannel.API,
        subject_ref: str | None = None,
        subject_ip: str | None = None,
        subject_user_agent: str | None = None,
    ) -> ConsentEvent:
        event = ConsentEvent(
            id=uuid.uuid4(),
            phone_number=PhoneNumber.parse(phone),
            kind=ConsentKind.GRANTED,
            channel=channel,
            consent_text=consent_text,
            actor=actor,
            occurred_at=self._clock.now(),
            subject_ref=subject_ref,
            subject_ip=subject_ip,
            subject_user_agent=subject_user_agent,
        )
        with self._uow as uow:
            uow.consents.append(event)
            uow.commit()
        # The subject is deliberately absent from this line. The masking processor knows how to
        # mask an E.164 number and nothing else, so an IP or a user-agent would reach the log
        # in clear — and neither is needed to operate the system. They exist to be read from the
        # trail during a contestation, which is a query against the table, not a log search.
        _logger.info(
            "consent_granted",
            phone=event.phone_number.value,  # masked by the logging processor
            channel=channel.value,
            actor=actor,
        )
        return event
