"""Release-held use case: due held messages go back to 'queued' and are enqueued."""

from datetime import timedelta

from sqlalchemy.orm import Session, sessionmaker

from sms.adapters.outbound.persistence.uow import SqlAlchemyUnitOfWork
from sms.application.release_held_messages import ReleaseHeldMessages
from sms.domain.model.ids import MessageId
from sms.domain.model.message import MessageStatus
from tests.unit.helpers import NOW, FixedClock, build_message


class RecordingSendQueue:
    def __init__(self) -> None:
        self.enqueued: list[MessageId] = []

    def enqueue_dispatch(self, message_id: MessageId) -> None:
        self.enqueued.append(message_id)


def test_releases_only_due_messages_and_enqueues_them(
    session_factory: sessionmaker[Session],
) -> None:
    due = build_message(idempotency_key="due", scheduled_at=NOW - timedelta(minutes=5))
    future = build_message(idempotency_key="future", scheduled_at=NOW + timedelta(hours=3))
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        uow.messages.add(due)
        uow.messages.add(future)
        uow.commit()

    queue = RecordingSendQueue()
    released = ReleaseHeldMessages(
        uow=SqlAlchemyUnitOfWork(session_factory), clock=FixedClock(NOW), queue=queue
    ).execute()

    assert released == 1
    assert queue.enqueued == [due.id]
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        released_message = uow.messages.get(due.id)
        untouched = uow.messages.get(future.id)
    assert released_message is not None and released_message.status is MessageStatus.QUEUED
    assert untouched is not None and untouched.status is MessageStatus.HELD


def test_noop_when_nothing_is_due(session_factory: sessionmaker[Session]) -> None:
    queue = RecordingSendQueue()
    released = ReleaseHeldMessages(
        uow=SqlAlchemyUnitOfWork(session_factory), clock=FixedClock(NOW), queue=queue
    ).execute()
    assert released == 0
    assert queue.enqueued == []
