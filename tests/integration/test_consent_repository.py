import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session, sessionmaker

from sms.adapters.outbound.persistence.models import ConsentEventRow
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


def test_subject_columns_round_trip_to_the_database(
    session_factory: sessionmaker[Session],
) -> None:
    event = ConsentEvent(
        id=uuid.uuid4(),
        phone_number=PHONE,
        kind=ConsentKind.GRANTED,
        channel=ConsentChannel.API,
        consent_text="I agree to receive OTP codes",
        actor="orders-service",
        occurred_at=NOW,
        subject_ref="user:42",
        # The longest textual IPv6 form the column is sized for, so the width is exercised
        # rather than assumed.
        subject_ip="::ffff:192.168.100.228",
        subject_user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    )
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        uow.consents.append(event)
        uow.commit()

    with session_factory() as session:
        row = session.get(ConsentEventRow, event.id)
        assert row is not None
        assert row.subject_ref == "user:42"
        assert row.subject_ip == "::ffff:192.168.100.228"
        assert row.subject_user_agent is not None
        assert row.subject_user_agent.startswith("Mozilla/5.0")


def test_consent_without_a_subject_still_persists(session_factory: sessionmaker[Session]) -> None:
    # The keyword path: a START over SMS grants consent and has no subject to report. The
    # columns must stay optional all the way down to the database.
    event = _event(ConsentKind.GRANTED, NOW)
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        uow.consents.append(event)
        uow.commit()

    with session_factory() as session:
        row = session.get(ConsentEventRow, event.id)
        assert row is not None
        assert (row.subject_ref, row.subject_ip, row.subject_user_agent) == (None, None, None)

    with SqlAlchemyUnitOfWork(session_factory) as uow:
        assert uow.consents.current_status(PHONE) is ConsentStatus.GRANTED


def test_trail_returns_events_most_recent_first(session_factory: sessionmaker[Session]) -> None:
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        uow.consents.append(_event(ConsentKind.GRANTED, NOW))
        uow.consents.append(_event(ConsentKind.REVOKED, NOW + timedelta(hours=1)))
        uow.consents.append(_event(ConsentKind.GRANTED, NOW + timedelta(hours=2)))
        uow.commit()

    with SqlAlchemyUnitOfWork(session_factory) as uow:
        trail = uow.consents.trail(PHONE, limit=50)

    assert [event.kind for event in trail] == [
        ConsentKind.GRANTED,
        ConsentKind.REVOKED,
        ConsentKind.GRANTED,
    ]
    assert [event.occurred_at for event in trail] == sorted(
        (event.occurred_at for event in trail), reverse=True
    )


def test_the_head_of_the_trail_is_the_current_status(
    session_factory: sessionmaker[Session],
) -> None:
    # The property the endpoint depends on: asking for both must not need two queries, because a
    # concurrent write falling between them would answer "granted" over a trail whose newest
    # event is a revocation.
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        uow.consents.append(_event(ConsentKind.GRANTED, NOW))
        uow.consents.append(_event(ConsentKind.REVOKED, NOW + timedelta(hours=1)))
        uow.commit()

    with SqlAlchemyUnitOfWork(session_factory) as uow:
        trail = uow.consents.trail(PHONE, limit=50)
        status = uow.consents.current_status(PHONE)

    assert trail[0].kind.value == status.value


def test_trail_is_capped_by_limit(session_factory: sessionmaker[Session]) -> None:
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        for hour in range(5):
            uow.consents.append(_event(ConsentKind.GRANTED, NOW + timedelta(hours=hour)))
        uow.commit()

    with SqlAlchemyUnitOfWork(session_factory) as uow:
        trail = uow.consents.trail(PHONE, limit=2)

    assert len(trail) == 2
    # The cap keeps the newest, not an arbitrary two.
    assert trail[0].occurred_at == NOW + timedelta(hours=4)


def test_trail_is_empty_for_a_number_with_no_events(
    session_factory: sessionmaker[Session],
) -> None:
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        assert uow.consents.trail(OTHER_PHONE, limit=50) == []


def test_trail_carries_the_subject_back_out_of_the_row(
    session_factory: sessionmaker[Session],
) -> None:
    # The reverse mapper had no consumer until now, so this is the first thing that proves the
    # subject columns survive the round trip as domain values rather than as raw strings.
    event = ConsentEvent(
        id=uuid.uuid4(),
        phone_number=PHONE,
        kind=ConsentKind.GRANTED,
        channel=ConsentChannel.API,
        consent_text="I agree to receive OTP codes",
        actor="orders-service",
        occurred_at=NOW,
        subject_ref="user:42",
        subject_ip="203.0.113.7",
        subject_user_agent="Mozilla/5.0",
    )
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        uow.consents.append(event)
        uow.commit()

    with SqlAlchemyUnitOfWork(session_factory) as uow:
        [restored] = uow.consents.trail(PHONE, limit=50)

    assert restored.phone_number == PHONE
    assert restored.channel is ConsentChannel.API
    assert restored.actor == "orders-service"
    assert restored.subject_ref == "user:42"
    assert restored.subject_ip == "203.0.113.7"
