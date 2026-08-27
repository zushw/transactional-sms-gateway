"""Integration fixtures: real Postgres and Redis via testcontainers, schema applied through
the same Alembic migrations used in production. Requires a running Docker daemon."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
from redis import Redis
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from testcontainers.postgres import PostgresContainer
from testcontainers.redis import RedisContainer

from sms.adapters.inbound.http.app import create_app
from sms.adapters.outbound.persistence.uow import SqlAlchemyUnitOfWork
from sms.config.settings import Settings
from sms.domain.model.consent import ConsentChannel, ConsentEvent, ConsentKind
from sms.domain.model.phone import PhoneNumber

PROJECT_ROOT = Path(__file__).resolve().parents[2]
INTEGRATION_DIR = Path(__file__).resolve().parent


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # This hook receives the whole session's items, not only this directory's — filter by path.
    for item in items:
        if item.path.is_relative_to(INTEGRATION_DIR):
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    with PostgresContainer("postgres:16-alpine", driver="psycopg") as container:
        yield container.get_connection_url()


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    with RedisContainer("redis:7-alpine") as container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(6379)
        yield f"redis://{host}:{port}/0"


@pytest.fixture(scope="session")
def engine(database_url: str) -> Iterator[Engine]:
    config = AlembicConfig(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")

    engine = create_engine(database_url)
    yield engine
    engine.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(bind=engine, expire_on_commit=False)
    with engine.begin() as connection:
        connection.execute(
            text("TRUNCATE messages, consent_events, provider_status_events, inbound_messages")
        )


TEST_SERVICE = "test-service"
TEST_API_KEY = "test-key"
TEST_FROM_NUMBER = "+14155552672"
# Used only to compute/validate X-Twilio-Signature offline (pure HMAC, no network).
TEST_WEBHOOK_TOKEN = "test-webhook-token"
# A template verified to stay GSM-7 and one segment.
TEST_VERIFICATION_TEMPLATE = (
    "{code} is your Acme verification code. It expires in {minute"
    "s} minutes. Do not share it. Reply STOP to opt out."
)


def build_settings(database_url: str, redis_url: str) -> Settings:
    return Settings(
        database_url=database_url,
        redis_url=redis_url,
        api_keys={TEST_SERVICE: TEST_API_KEY},
        from_numbers=[TEST_FROM_NUMBER],
        default_from_number=TEST_FROM_NUMBER,
        price_per_segment_usd=Decimal("0.0079"),
        twilio_auth_token=TEST_WEBHOOK_TOKEN,
        verification_template=TEST_VERIFICATION_TEMPLATE,
    )


@pytest.fixture
def client(database_url: str, redis_url: str, engine: Engine) -> Iterator[TestClient]:
    app = create_app(build_settings(database_url, redis_url))
    with TestClient(app) as test_client:
        yield test_client


def append_consent_event(
    session_factory: sessionmaker[Session],
    phone: str = "+14155552671",
    kind: ConsentKind = ConsentKind.GRANTED,
    occurred_at: datetime | None = None,
) -> None:
    """Test helper: append a consent event straight through the repository (no HTTP).
    Pass ``occurred_at`` when the test also appends events with a fixed clock — the current
    status is the event with the latest occurred_at."""
    event = ConsentEvent(
        id=uuid.uuid4(),
        phone_number=PhoneNumber(phone),
        kind=kind,
        channel=ConsentChannel.API,
        consent_text="Test consent text" if kind is ConsentKind.GRANTED else None,
        actor="test-fixture",
        occurred_at=occurred_at if occurred_at is not None else datetime.now(UTC),
    )
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        uow.consents.append(event)
        uow.commit()


@pytest.fixture
def redis_client(redis_url: str) -> Iterator[Redis]:
    client = Redis.from_url(redis_url)
    client.flushdb()
    yield client
    client.flushdb()
    client.close()
