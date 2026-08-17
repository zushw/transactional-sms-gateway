import dataclasses
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session, sessionmaker

from sms.adapters.outbound.persistence.uow import SqlAlchemyUnitOfWork
from sms.domain.errors import DuplicateIdempotencyKeyError
from sms.domain.model.ids import IdempotencyKey, MessageId
from sms.domain.model.message import MessageStatus
from tests.unit.helpers import NOW, build_message


def test_add_then_get_roundtrips_every_field(session_factory: sessionmaker[Session]) -> None:
    message = build_message()
    uow = SqlAlchemyUnitOfWork(session_factory)
    with uow:
        uow.messages.add(message)
        uow.commit()

    with uow:
        loaded = uow.messages.get(message.id)

    assert loaded is not None
    assert dataclasses.asdict(loaded) == dataclasses.asdict(message)


def test_get_returns_none_for_unknown_id(session_factory: sessionmaker[Session]) -> None:
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        assert uow.messages.get(MessageId.new()) is None


def test_get_by_idempotency_key(session_factory: sessionmaker[Session]) -> None:
    message = build_message(idempotency_key="lookup-key")
    uow = SqlAlchemyUnitOfWork(session_factory)
    with uow:
        uow.messages.add(message)
        uow.commit()

    with uow:
        found = uow.messages.get_by_idempotency_key(IdempotencyKey("lookup-key"))
        missing = uow.messages.get_by_idempotency_key(IdempotencyKey("other-key"))

    assert found is not None and found.id == message.id
    assert missing is None


def test_duplicate_idempotency_key_raises_typed_domain_error(
    session_factory: sessionmaker[Session],
) -> None:
    uow = SqlAlchemyUnitOfWork(session_factory)
    with uow:
        uow.messages.add(build_message(idempotency_key="same-key"))
        uow.commit()

    # The unique constraint fires at commit and is translated by the UnitOfWork so the
    # application layer never sees SQLAlchemy exceptions.
    with (
        SqlAlchemyUnitOfWork(session_factory) as second,
        pytest.raises(DuplicateIdempotencyKeyError),
    ):
        second.messages.add(build_message(idempotency_key="same-key"))
        second.commit()


def test_save_persists_state_mutations(session_factory: sessionmaker[Session]) -> None:
    message = build_message()
    uow = SqlAlchemyUnitOfWork(session_factory)
    with uow:
        uow.messages.add(message)
        uow.commit()

    later = NOW + timedelta(seconds=5)
    with uow:
        loaded = uow.messages.get(message.id)
        assert loaded is not None
        loaded.mark_sending(later)
        loaded.mark_sent("SM123", later)
        uow.messages.save(loaded)
        uow.commit()

    with uow:
        reloaded = uow.messages.get(message.id)

    assert reloaded is not None
    assert reloaded.status is MessageStatus.SENT
    assert reloaded.provider_sid == "SM123"
    assert reloaded.sent_at == later

    with uow:
        assert uow.messages.get_by_provider_sid("SM123") is not None


def test_list_held_due_returns_only_due_messages(
    session_factory: sessionmaker[Session],
) -> None:
    due = build_message(idempotency_key="due", scheduled_at=NOW - timedelta(minutes=1))
    future = build_message(idempotency_key="future", scheduled_at=NOW + timedelta(hours=2))
    queued = build_message(idempotency_key="queued")

    uow = SqlAlchemyUnitOfWork(session_factory)
    with uow:
        for message in (due, future, queued):
            uow.messages.add(message)
        uow.commit()

    with uow:
        released = uow.messages.list_held_due(now=NOW, limit=10)

    assert [message.id for message in released] == [due.id]


def test_purge_bodies_nulls_old_bodies_and_keeps_metadata(
    session_factory: sessionmaker[Session],
) -> None:
    old = build_message(idempotency_key="old", now=NOW - timedelta(days=31))
    fresh = build_message(idempotency_key="fresh", now=NOW)
    uow = SqlAlchemyUnitOfWork(session_factory)
    with uow:
        uow.messages.add(old)
        uow.messages.add(fresh)
        uow.commit()

    cutoff = NOW - timedelta(days=30)
    with uow:
        purged_count = uow.messages.purge_bodies_older_than(cutoff=cutoff, purged_at=NOW)
        uow.commit()

    assert purged_count == 1
    with uow:
        purged = uow.messages.get(old.id)
        kept = uow.messages.get(fresh.id)

    assert purged is not None
    assert purged.body is None
    assert purged.body_purged_at == NOW
    assert purged.segment_count == 1  # metadata survives
    assert kept is not None and kept.body is not None


def test_list_stuck_sending(session_factory: sessionmaker[Session]) -> None:
    stuck = build_message(idempotency_key="stuck")
    stuck.mark_sending(NOW - timedelta(minutes=30))
    healthy = build_message(idempotency_key="healthy")
    healthy.mark_sending(NOW)

    uow = SqlAlchemyUnitOfWork(session_factory)
    with uow:
        uow.messages.add(stuck)
        uow.messages.add(healthy)
        uow.commit()

    with uow:
        found = uow.messages.list_stuck_sending(older_than=NOW - timedelta(minutes=10), limit=10)

    assert [message.id for message in found] == [stuck.id]


def test_uow_rolls_back_on_error(session_factory: sessionmaker[Session]) -> None:
    message = build_message()
    with pytest.raises(RuntimeError, match="boom"), SqlAlchemyUnitOfWork(session_factory) as uow:
        uow.messages.add(message)
        raise RuntimeError("boom")

    with SqlAlchemyUnitOfWork(session_factory) as uow:
        assert uow.messages.get(message.id) is None


def test_timestamps_roundtrip_as_aware_utc(session_factory: sessionmaker[Session]) -> None:
    # Guard: timestamptz columns come back aware, comparable with UTC datetimes.
    message = build_message()
    uow = SqlAlchemyUnitOfWork(session_factory)
    with uow:
        uow.messages.add(message)
        uow.commit()
    with uow:
        loaded = uow.messages.get(message.id)
    assert loaded is not None
    assert loaded.created_at == datetime(2026, 8, 13, 15, 0, tzinfo=UTC)
