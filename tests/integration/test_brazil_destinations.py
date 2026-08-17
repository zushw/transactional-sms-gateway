"""Brazilian destinations end to end: scope gate, per-country pricing and the Brazilian
quiet-hours window (D-026).

The gateway stays US-only by default; Brazil is enabled by configuration
(``SMS_ALLOWED_COUNTRY_CODES='[1,55]'``), which is what these tests exercise on both sides.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from sms.adapters.inbound.http.app import create_app
from sms.adapters.outbound.persistence.uow import SqlAlchemyUnitOfWork
from sms.application.send_message import SendConfig, SendMessage, SendMessageCommand
from sms.domain.model.ids import MessageId
from sms.domain.model.message import MessageStatus
from sms.domain.model.phone import BRAZIL_COUNTRY_CODE, US_COUNTRY_CODE
from sms.domain.model.quiet_hours import BRAZIL_QUIET_HOURS
from tests.integration.conftest import (
    TEST_API_KEY,
    TEST_FROM_NUMBER,
    append_consent_event,
    build_settings,
)
from tests.unit.helpers import FixedClock

BRAZIL_PHONE = "+5511912345678"
BRAZIL_TIMEZONE = "America/Sao_Paulo"


@pytest.fixture
def brazil_client(database_url: str, redis_url: str, engine: Engine) -> Iterator[TestClient]:
    """A gateway configured to serve Brazil, with the real Brazilian price per segment."""
    settings = build_settings(database_url, redis_url).model_copy(
        update={
            "allowed_country_codes": [US_COUNTRY_CODE, BRAZIL_COUNTRY_CODE],
            "price_per_segment_usd_by_country": {BRAZIL_COUNTRY_CODE: Decimal("0.03")},
        }
    )
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client


def _post(client: TestClient, body: dict[str, Any]) -> Any:
    return client.post(
        "/v1/messages",
        json=body,
        headers={"X-API-Key": TEST_API_KEY, "Idempotency-Key": f"br-{uuid.uuid4()}"},
    )


def test_brazilian_destination_is_rejected_by_default(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    """The default configuration is US-only, so enabling Brazil is a deliberate act."""
    append_consent_event(session_factory, BRAZIL_PHONE)

    response = _post(client, {"to": BRAZIL_PHONE, "body": "Seu codigo e 123456", "urgent": True})

    assert response.status_code == 400
    payload = response.json()
    assert payload["code"] == "unsupported_destination_country"
    assert payload["details"]["country_code"] == BRAZIL_COUNTRY_CODE


def test_brazilian_destination_is_accepted_when_enabled(
    brazil_client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    append_consent_event(session_factory, BRAZIL_PHONE)

    response = _post(
        brazil_client, {"to": BRAZIL_PHONE, "body": "Seu codigo e 123456", "urgent": True}
    )

    assert response.status_code == 202
    assert response.json()["status"] == "queued"


def test_brazilian_price_per_segment_is_applied(
    brazil_client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    """A single global price would understate Brazil by ~2.5x (0.0079 vs 0.03)."""
    append_consent_event(session_factory, BRAZIL_PHONE)

    response = _post(
        brazil_client, {"to": BRAZIL_PHONE, "body": "Seu codigo e 123456", "urgent": True}
    )

    assert response.status_code == 202
    body = response.json()
    assert body["segments"] == {"encoding": "gsm7", "count": 1}
    assert Decimal(body["estimated_cost_usd"]) == Decimal("0.03")


def test_accented_body_doubles_the_segment_count(
    brazil_client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    """The trap that makes Brazilian estimates wrong: one accented character switches the
    encoding to UCS-2, cutting the segment from 160 to 70 characters."""
    append_consent_event(session_factory, BRAZIL_PHONE)
    # Same length, one character apart: 80 chars is one GSM-7 segment (limit 160) but two
    # UCS-2 segments (limit 70). Written arithmetically so the point cannot rot into a
    # miscounted string literal.
    plain = "a" * 80
    accented = "ç" + "a" * 79

    plain_response = _post(brazil_client, {"to": BRAZIL_PHONE, "body": plain, "urgent": True})
    accented_response = _post(brazil_client, {"to": BRAZIL_PHONE, "body": accented, "urgent": True})

    assert plain_response.json()["segments"] == {"encoding": "gsm7", "count": 1}
    assert accented_response.json()["segments"]["encoding"] == "ucs2"
    assert accented_response.json()["segments"]["count"] == 2


class RecordingSendQueue:
    def __init__(self) -> None:
        self.enqueued: list[MessageId] = []

    def enqueue_dispatch(self, message_id: MessageId) -> None:
        self.enqueued.append(message_id)


def _brazil_send_use_case(
    session_factory: sessionmaker[Session], now: datetime, queue: RecordingSendQueue
) -> SendMessage:
    return SendMessage(
        uow=SqlAlchemyUnitOfWork(session_factory),
        clock=FixedClock(now),
        queue=queue,
        config=SendConfig(
            from_numbers=(TEST_FROM_NUMBER,),
            default_from_number=TEST_FROM_NUMBER,
            price_per_segment_usd=Decimal("0.0079"),
            allowed_country_codes=frozenset({US_COUNTRY_CODE, BRAZIL_COUNTRY_CODE}),
            quiet_hours_by_country={BRAZIL_COUNTRY_CODE: BRAZIL_QUIET_HOURS},
        ),
    )


def _sao_paulo(year: int, month: int, day: int, hour: int) -> datetime:
    return datetime(year, month, day, hour, tzinfo=ZoneInfo(BRAZIL_TIMEZONE)).astimezone(UTC)


def test_sunday_notification_is_held_until_monday_morning(
    session_factory: sessionmaker[Session],
) -> None:
    """The Brazilian rule the US window has no equivalent for. A fixed clock is the only way
    to assert it: the endpoint tests cannot choose which weekday they run on."""
    append_consent_event(session_factory, BRAZIL_PHONE)
    queue = RecordingSendQueue()
    sunday_noon = _sao_paulo(2026, 8, 16, 12)  # 2026-08-16 is a Sunday

    result = _brazil_send_use_case(session_factory, sunday_noon, queue).execute(
        SendMessageCommand(
            to=BRAZIL_PHONE,
            body="Seu cadastro foi atualizado",
            urgent=False,
            recipient_timezone=BRAZIL_TIMEZONE,
            from_number=None,
            idempotency_key=f"br-sunday-{uuid.uuid4()}",
            requester="test-service",
        )
    )

    assert result.message.status is MessageStatus.HELD
    assert result.message.scheduled_at == _sao_paulo(2026, 8, 17, 9)  # Monday 09:00 local
    assert queue.enqueued == []  # held messages are released by the sweeper, not enqueued now


def test_urgent_otp_ignores_the_brazilian_window_including_sunday(
    session_factory: sessionmaker[Session],
) -> None:
    """Quiet hours must never delay a 2FA code — the same exemption D-002 grants in the US."""
    append_consent_event(session_factory, BRAZIL_PHONE)
    queue = RecordingSendQueue()

    result = _brazil_send_use_case(session_factory, _sao_paulo(2026, 8, 16, 3), queue).execute(
        SendMessageCommand(
            to=BRAZIL_PHONE,
            body="Seu codigo e 123456",
            urgent=True,
            recipient_timezone=None,
            from_number=None,
            idempotency_key=f"br-otp-{uuid.uuid4()}",
            requester="test-service",
        )
    )

    assert result.message.status is MessageStatus.QUEUED
    assert result.message.scheduled_at is None
    assert queue.enqueued == [result.message.id]


def test_replay_survives_narrowing_the_served_countries(
    session_factory: sessionmaker[Session],
) -> None:
    """A replay reads an already-accepted request, so it must keep working even after Brazil
    is switched off — the same invariant the consent gate respects (D-013). Placing the
    country check before the replay lookup would turn these into 400s."""
    append_consent_event(session_factory, BRAZIL_PHONE)
    queue = RecordingSendQueue()
    key = f"br-replay-{uuid.uuid4()}"
    command = SendMessageCommand(
        to=BRAZIL_PHONE,
        body="Seu codigo e 123456",
        urgent=True,
        recipient_timezone=None,
        from_number=None,
        idempotency_key=key,
        requester="test-service",
    )
    now = _sao_paulo(2026, 8, 17, 10)
    accepted = _brazil_send_use_case(session_factory, now, queue).execute(command)
    assert accepted.created is True

    us_only = SendMessage(
        uow=SqlAlchemyUnitOfWork(session_factory),
        clock=FixedClock(now),
        queue=queue,
        config=SendConfig(
            from_numbers=(TEST_FROM_NUMBER,),
            default_from_number=TEST_FROM_NUMBER,
            price_per_segment_usd=Decimal("0.0079"),
            allowed_country_codes=frozenset({US_COUNTRY_CODE}),
        ),
    )
    replayed = us_only.execute(command)

    assert replayed.created is False
    assert replayed.message.id == accepted.message.id


def test_unserved_country_wins_over_the_missing_timezone_error(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    """A non-urgent send to a country we do not serve must name the real problem. Reporting a
    missing recipient_timezone — and quoting the US window while doing it — points the caller
    at a field that would not help."""
    append_consent_event(session_factory, BRAZIL_PHONE)

    response = _post(
        client, {"to": BRAZIL_PHONE, "body": "Seu cadastro foi atualizado", "urgent": False}
    )

    assert response.status_code == 400
    assert response.json()["code"] == "unsupported_destination_country"
