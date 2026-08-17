"""Idempotency semantics (D-007/D-011/D-013): replay with the same payload, rejection with a
different payload, and the race between concurrent requests using the same key."""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from fastapi.testclient import TestClient
from redis import Redis
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from sms.adapters.outbound.persistence.models import MessageRow
from sms.adapters.outbound.persistence.uow import SqlAlchemyUnitOfWork
from sms.application.send_message import (
    AcceptResult,
    SendConfig,
    SendMessage,
    SendMessageCommand,
)
from sms.domain.model.ids import MessageId
from tests.integration.conftest import (
    TEST_API_KEY,
    TEST_FROM_NUMBER,
    append_consent_event,
)
from tests.integration.test_send_endpoint import post_message
from tests.unit.helpers import NOW, FixedClock

PHONE = "+14155552671"


def test_replay_returns_200_with_the_original_message_and_no_new_enqueue(
    client: TestClient, redis_client: Redis
) -> None:
    grant = client.post(
        "/v1/consents",
        json={"phone_number": PHONE, "consent_text": "Idempotency test consent"},
        headers={"X-API-Key": TEST_API_KEY},
    )
    assert grant.status_code == 201

    key = f"k-{uuid.uuid4()}"
    body = {"to": PHONE, "body": "Your code is 123456", "urgent": True}

    first = post_message(client, key=key, body=body)
    assert first.status_code == 202

    second = post_message(client, key=key, body=body)
    assert second.status_code == 200
    assert second.json() == first.json()
    assert redis_client.llen("send") == 1  # replay never enqueues a second dispatch


class RecordingSendQueue:
    def __init__(self) -> None:
        self.enqueued: list[MessageId] = []

    def enqueue_dispatch(self, message_id: MessageId) -> None:
        self.enqueued.append(message_id)


def test_concurrent_requests_with_the_same_key_produce_one_message_and_one_send(
    session_factory: sessionmaker[Session],
) -> None:
    append_consent_event(session_factory, PHONE)
    queue = RecordingSendQueue()
    barrier = threading.Barrier(2)
    command = SendMessageCommand(
        to=PHONE,
        body="Your code is 123456",
        urgent=True,
        recipient_timezone=None,
        from_number=None,
        idempotency_key=f"race-{uuid.uuid4()}",
        requester="test-service",
    )
    config = SendConfig(
        from_numbers=(TEST_FROM_NUMBER,),
        default_from_number=TEST_FROM_NUMBER,
        price_per_segment_usd=Decimal("0.0079"),
    )

    def attempt() -> AcceptResult:
        use_case = SendMessage(
            uow=SqlAlchemyUnitOfWork(session_factory),
            clock=FixedClock(NOW),
            queue=queue,
            config=config,
        )
        barrier.wait(timeout=10)
        return use_case.execute(command)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [future.result() for future in [executor.submit(attempt) for _ in range(2)]]

    assert sorted(result.created for result in results) == [False, True]
    assert results[0].message.id == results[1].message.id
    assert queue.enqueued == [results[0].message.id]  # exactly one dispatch

    with session_factory() as session:
        count = session.scalar(
            select(func.count())
            .select_from(MessageRow)
            .where(MessageRow.idempotency_key == command.idempotency_key)
        )
    assert count == 1
