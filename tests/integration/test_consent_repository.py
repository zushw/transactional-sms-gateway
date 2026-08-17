import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session, sessionmaker

from sms.adapters.outbound.persistence.uow import SqlAlchemyUnitOfWork
from sms.domain.model.consent import (
    ConsentChannel,
    ConsentEvent,
    ConsentKind,
    ConsentStatus,
)
from sms.domain.model.phone import PhoneNumber

NOW = datetime(2026, 8, 13, 15, 0, tzinfo=UTC)
PHONE = PhoneNumber("+14155552671")
OTHER_PHONE = PhoneNumber("+14155552672")


def _event(kind: ConsentKind, occurred_at: datetime, phone: PhoneNumber = PHONE) -> ConsentEvent:
    return ConsentEvent(
        id=uuid.uuid4(),
        phone_number=phone,
        kind=kind,
        channel=ConsentChannel.API,
        consent_text="I agree to receive OTP codes" if kind is ConsentKind.GRANTED else None,
        actor="billing-service",
        occurred_at=occurred_at,
    )


def test_status_is_none_without_events(session_factory: sessionmaker[Session]) -> None:
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        assert uow.consents.current_status(PHONE) is ConsentStatus.NONE


def test_latest_event_wins(session_factory: sessionmaker[Session]) -> None:
    uow = SqlAlchemyUnitOfWork(session_factory)
    with uow:
        uow.consents.append(_event(ConsentKind.GRANTED, NOW))
        uow.consents.append(_event(ConsentKind.REVOKED, NOW + timedelta(minutes=1)))
        uow.commit()

    with uow:
        assert uow.consents.current_status(PHONE) is ConsentStatus.REVOKED

    with uow:
        uow.consents.append(_event(ConsentKind.GRANTED, NOW + timedelta(minutes=2)))
        uow.commit()

    with uow:
        assert uow.consents.current_status(PHONE) is ConsentStatus.GRANTED


def test_status_is_per_phone_number(session_factory: sessionmaker[Session]) -> None:
    uow = SqlAlchemyUnitOfWork(session_factory)
    with uow:
        uow.consents.append(_event(ConsentKind.GRANTED, NOW))
        uow.commit()

    with uow:
        assert uow.consents.current_status(PHONE) is ConsentStatus.GRANTED
        assert uow.consents.current_status(OTHER_PHONE) is ConsentStatus.NONE
