"""Maintenance jobs (D-014): stuck-sending reconciliation, orphaned-queued re-enqueue and
the 30-day body retention purge."""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy.orm import Session, sessionmaker

from sms.adapters.outbound.persistence.uow import SqlAlchemyUnitOfWork
from sms.application import sweep_stuck_messages as sweep_module
from sms.application.purge_message_bodies import PurgeMessageBodies
from sms.application.sweep_stuck_messages import (
    SweepConfig,
    SweepResult,
    SweepStuckMessages,
)
from sms.domain.model.ids import MessageId
from sms.domain.model.inbound import InboundMessage, Keyword
from sms.domain.model.message import Message, MessageStatus
from sms.domain.model.phone import PhoneNumber
from tests.unit.helpers import NOW, FixedClock, build_message, capture_module_events

SWEEP_CONFIG = SweepConfig(stuck_sending_after_seconds=600, requeue_queued_after_seconds=300)


class RecordingSendQueue:
    def __init__(self) -> None:
        self.enqueued: list[MessageId] = []

    def enqueue_dispatch(self, message_id: MessageId) -> None:
        self.enqueued.append(message_id)


def _persist(session_factory: sessionmaker[Session], *messages: Message) -> None:
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        for message in messages:
            uow.messages.add(message)
        uow.commit()


def _status(session_factory: sessionmaker[Session], message_id: MessageId) -> MessageStatus:
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        message = uow.messages.get(message_id)
        assert message is not None
        return message.status


class TestSweep:
    def _sweeper(
        self, session_factory: sessionmaker[Session], queue: RecordingSendQueue
    ) -> SweepStuckMessages:
        return SweepStuckMessages(
            uow=SqlAlchemyUnitOfWork(session_factory),
            clock=FixedClock(NOW),
            queue=queue,
            config=SWEEP_CONFIG,
        )

    def test_stuck_sending_is_failed_for_reconciliation_and_never_resent(
        self, session_factory: sessionmaker[Session]
    ) -> None:
        stuck = build_message(idempotency_key="stuck")
        stuck.mark_sending(NOW - timedelta(minutes=30))
        healthy = build_message(idempotency_key="healthy")
        healthy.mark_sending(NOW - timedelta(minutes=1))
        _persist(session_factory, stuck, healthy)
        queue = RecordingSendQueue()

        result = self._sweeper(session_factory, queue).execute()

        assert result.failed_for_reconciliation == 1
        assert queue.enqueued == []  # reconciliation is manual by design (D-006)
        assert _status(session_factory, stuck.id) is MessageStatus.FAILED
        with SqlAlchemyUnitOfWork(session_factory) as uow:
            failed = uow.messages.get(stuck.id)
            assert failed is not None
            assert failed.provider_error_code == "reconciliation_required"
        assert _status(session_factory, healthy.id) is MessageStatus.SENDING

    def test_the_heartbeat_is_emitted_even_when_nothing_was_swept(
        self, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The dead-beat alarm is the *absence* of sweep_completed, so a sweep that found
        nothing has to say so — otherwise an idle healthy gateway looks exactly like a beat that
        has died, and the alarm fires until whoever is on call learns to ignore it."""
        logs = capture_module_events(monkeypatch, sweep_module)

        result = self._sweeper(session_factory, RecordingSendQueue()).execute()

        assert result == SweepResult(failed_for_reconciliation=0, requeued=0)
        heartbeats = [entry for entry in logs if entry["event"] == "sweep_completed"]
        assert len(heartbeats) == 1
        assert heartbeats[0]["failed_for_reconciliation"] == 0
        assert heartbeats[0]["requeued"] == 0

    def test_the_heartbeat_reports_what_the_sweep_did(
        self, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stuck = build_message(idempotency_key="stuck")
        stuck.mark_sending(NOW - timedelta(minutes=30))
        _persist(session_factory, stuck)
        logs = capture_module_events(monkeypatch, sweep_module)

        self._sweeper(session_factory, RecordingSendQueue()).execute()

        heartbeat = next(entry for entry in logs if entry["event"] == "sweep_completed")
        assert heartbeat["failed_for_reconciliation"] == 1
        assert heartbeat["requeued"] == 0

    def test_orphaned_queued_is_reenqueued_once(
        self, session_factory: sessionmaker[Session]
    ) -> None:
        orphaned = build_message(idempotency_key="orphaned", now=NOW - timedelta(minutes=10))
        fresh = build_message(idempotency_key="fresh", now=NOW)
        _persist(session_factory, orphaned, fresh)
        queue = RecordingSendQueue()
        sweeper = self._sweeper(session_factory, queue)

        first = sweeper.execute()
        assert first.requeued == 1
        assert queue.enqueued == [orphaned.id]
        assert _status(session_factory, orphaned.id) is MessageStatus.QUEUED

        # The sweep touched updated_at, so an immediate second sweep must not re-enqueue.
        second = sweeper.execute()
        assert second.requeued == 0
        assert queue.enqueued == [orphaned.id]


class TestPurge:
    def test_old_bodies_are_nulled_and_fresh_ones_kept(
        self, session_factory: sessionmaker[Session]
    ) -> None:
        old = build_message(idempotency_key="old", now=NOW - timedelta(days=31))
        fresh = build_message(idempotency_key="fresh", now=NOW - timedelta(days=1))
        _persist(session_factory, old, fresh)
        old_inbound = InboundMessage(
            id=uuid.uuid4(),
            provider="twilio",
            provider_sid="SMoldinbound",
            from_number=PhoneNumber("+14155552671"),
            to_number=PhoneNumber("+14155552672"),
            body="STOP",
            matched_keyword=Keyword.STOP,
            received_at=NOW - timedelta(days=31),
            processed_at=None,
            body_purged_at=None,
        )
        with SqlAlchemyUnitOfWork(session_factory) as uow:
            assert uow.inbounds.add_if_absent(old_inbound) is True
            uow.commit()

        result = PurgeMessageBodies(
            uow=SqlAlchemyUnitOfWork(session_factory),
            clock=FixedClock(NOW),
            retention_days=30,
        ).execute()

        assert result.messages_purged == 1
        assert result.inbound_purged == 1
        with SqlAlchemyUnitOfWork(session_factory) as uow:
            purged = uow.messages.get(old.id)
            kept = uow.messages.get(fresh.id)
        assert purged is not None
        assert purged.body is None
        assert purged.body_purged_at == NOW
        assert purged.segment_count == 1  # metadata and status survive
        assert kept is not None
        assert kept.body is not None
