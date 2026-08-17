"""POST /v1/messages and GET /v1/messages/{id} through the real HTTP stack (TestClient),
real Postgres and real Redis (the accepted message must land in the Celery 'send' list)."""

import uuid
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from redis import Redis

from tests.integration.conftest import TEST_API_KEY, TEST_FROM_NUMBER

# Fixed-offset IANA zones (sign inverted by convention: Etc/GMT+5 == UTC-5). Used to pick, at
# runtime, a timezone where the quiet-hours window is deterministically open or closed —
# with a 1h buffer so the wall clock cannot cross the boundary mid-test.
_ETC_ZONES = (
    ["Etc/GMT"] + [f"Etc/GMT+{i}" for i in range(1, 13)] + [f"Etc/GMT-{i}" for i in range(1, 15)]
)


def _zone_with_local_hour(wanted: set[int]) -> str:
    now = datetime.now(UTC)
    for name in _ETC_ZONES:
        if now.astimezone(ZoneInfo(name)).hour in wanted:
            return name
    raise AssertionError("no fixed-offset zone matches the wanted hours")


def open_window_zone() -> str:
    return _zone_with_local_hour(set(range(9, 20)))


def closed_window_zone() -> str:
    return _zone_with_local_hour({22, 23, 0, 1, 2, 3, 4, 5, 6})


def post_message(
    client: TestClient,
    *,
    key: str,
    body: dict[str, Any],
    api_key: str = TEST_API_KEY,
) -> Any:
    return client.post(
        "/v1/messages",
        json=body,
        headers={"X-API-Key": api_key, "Idempotency-Key": key},
    )


class TestAccept:
    def test_urgent_message_is_queued_and_lands_in_the_send_queue(
        self, client: TestClient, redis_client: Redis
    ) -> None:
        response = post_message(
            client,
            key=f"k-{uuid.uuid4()}",
            body={"to": "+14155552671", "body": "Your code is 123456", "urgent": True},
        )
        assert response.status_code == 202
        payload = response.json()
        assert payload["status"] == "queued"
        assert payload["scheduled_at"] is None
        assert payload["segments"] == {"encoding": "gsm7", "count": 1}
        assert payload["estimated_cost_usd"] == "0.00790"
        assert redis_client.llen("send") == 1

    def test_message_inside_window_is_queued(self, client: TestClient, redis_client: Redis) -> None:
        response = post_message(
            client,
            key=f"k-{uuid.uuid4()}",
            body={
                "to": "+14155552671",
                "body": "Order shipped",
                "recipient_timezone": open_window_zone(),
            },
        )
        assert response.status_code == 202
        assert response.json()["status"] == "queued"

    def test_message_outside_window_is_held_and_not_enqueued(
        self, client: TestClient, redis_client: Redis
    ) -> None:
        response = post_message(
            client,
            key=f"k-{uuid.uuid4()}",
            body={
                "to": "+14155552671",
                "body": "Order shipped",
                "recipient_timezone": closed_window_zone(),
            },
        )
        assert response.status_code == 202
        payload = response.json()
        assert payload["status"] == "held"
        assert payload["scheduled_at"] is not None
        assert redis_client.llen("send") == 0

    def test_emoji_body_reports_ucs2_and_tripled_cost(
        self, client: TestClient, redis_client: Redis
    ) -> None:
        response = post_message(
            client,
            key=f"k-{uuid.uuid4()}",
            body={"to": "+14155552671", "body": "🚀" * 40 + "a", "urgent": True},
        )
        payload = response.json()
        # 81 UTF-16 code units -> 2 UCS-2 segments; cost = 2 * 0.0079.
        assert payload["segments"] == {"encoding": "ucs2", "count": 2}
        assert payload["estimated_cost_usd"] == "0.01580"


class TestValidation:
    def test_number_from_an_unserved_country_is_rejected(self, client: TestClient) -> None:
        """Still a 400, but the code now distinguishes "not a phone number" from "a real
        number in a country we do not serve" — the default configuration is US-only."""
        response = post_message(
            client,
            key=f"k-{uuid.uuid4()}",
            body={"to": "+447911123456", "body": "hi", "urgent": True},
        )
        assert response.status_code == 400
        assert response.json()["code"] == "unsupported_destination_country"

    def test_unparseable_number_is_still_rejected_as_invalid(self, client: TestClient) -> None:
        response = post_message(
            client,
            key=f"k-{uuid.uuid4()}",
            body={"to": "not-a-number", "body": "hi", "urgent": True},
        )
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_phone_number"

    def test_non_urgent_without_timezone_is_rejected(self, client: TestClient) -> None:
        response = post_message(
            client, key=f"k-{uuid.uuid4()}", body={"to": "+14155552671", "body": "hi"}
        )
        assert response.status_code == 400
        assert response.json()["code"] == "recipient_timezone_required"

    def test_unknown_from_number_is_rejected(self, client: TestClient) -> None:
        response = post_message(
            client,
            key=f"k-{uuid.uuid4()}",
            body={
                "to": "+14155552671",
                "body": "hi",
                "urgent": True,
                "from_number": "+14155550999",
            },
        )
        assert response.status_code == 400
        assert response.json()["code"] == "unknown_from_number"

    def test_missing_idempotency_key_header_is_rejected(self, client: TestClient) -> None:
        response = client.post(
            "/v1/messages",
            json={"to": "+14155552671", "body": "hi", "urgent": True},
            headers={"X-API-Key": TEST_API_KEY},
        )
        assert response.status_code == 400
        assert response.json()["code"] == "validation_error"

    def test_reusing_a_key_with_a_different_payload_returns_409(self, client: TestClient) -> None:
        key = f"k-{uuid.uuid4()}"
        first = post_message(
            client, key=key, body={"to": "+14155552671", "body": "hi", "urgent": True}
        )
        assert first.status_code == 202
        second = post_message(
            client, key=key, body={"to": "+14155552671", "body": "DIFFERENT", "urgent": True}
        )
        assert second.status_code == 409
        assert second.json()["code"] == "idempotency_key_reuse"


class TestAuth:
    def test_missing_api_key(self, client: TestClient) -> None:
        response = client.post(
            "/v1/messages",
            json={"to": "+14155552671", "body": "hi", "urgent": True},
            headers={"Idempotency-Key": "k-1"},
        )
        assert response.status_code == 401
        assert response.json()["code"] == "invalid_api_key"

    def test_wrong_api_key(self, client: TestClient) -> None:
        response = post_message(
            client,
            key="k-1",
            body={"to": "+14155552671", "body": "hi", "urgent": True},
            api_key="wrong",
        )
        assert response.status_code == 401


class TestGet:
    def test_returns_full_message_state(self, client: TestClient) -> None:
        accepted = post_message(
            client,
            key=f"k-{uuid.uuid4()}",
            body={"to": "+14155552671", "body": "Your code is 123456", "urgent": True},
        ).json()
        response = client.get(f"/v1/messages/{accepted['id']}", headers={"X-API-Key": TEST_API_KEY})
        assert response.status_code == 200
        payload = response.json()
        assert payload["to"] == "+14155552671"
        assert payload["from_number"] == TEST_FROM_NUMBER
        assert payload["status"] in {"queued", "sending"}
        assert payload["requester"] == "test-service"
        assert payload["provider_sid"] is None

    def test_unknown_id_returns_404(self, client: TestClient) -> None:
        response = client.get(f"/v1/messages/{uuid.uuid4()}", headers={"X-API-Key": TEST_API_KEY})
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"

    def test_requires_auth(self, client: TestClient) -> None:
        response = client.get(f"/v1/messages/{uuid.uuid4()}")
        assert response.status_code == 401


@pytest.fixture(autouse=True)
def _clean_redis(redis_client: Redis) -> None:
    """Every test in this module asserts on queue contents; pulling the redis_client fixture
    flushes the broker before and after each test."""


@pytest.fixture(autouse=True)
def _grant_demo_consent(client: TestClient) -> None:
    """Sending requires registered consent (D-003); the standard test recipient starts
    granted, via the same public endpoint the calling services use."""
    response = client.post(
        "/v1/consents",
        json={"phone_number": "+14155552671", "consent_text": "Integration test consent"},
        headers={"X-API-Key": TEST_API_KEY},
    )
    assert response.status_code == 201
