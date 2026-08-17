"""DLR webhook endpoint: signature validation (fail closed) and fast-2xx enqueueing.

Signatures are computed offline with the same RequestValidator Twilio uses — no network.
"""

from fastapi.testclient import TestClient
from redis import Redis
from twilio.request_validator import RequestValidator

from tests.integration.conftest import TEST_WEBHOOK_TOKEN

WEBHOOK_URL = "http://testserver/webhooks/twilio/status"

PARAMS = {
    "MessageSid": "SM123",
    "MessageStatus": "delivered",
    "To": "+14155552671",
    "From": "+14155552672",
}


def _signature(params: dict[str, str], token: str = TEST_WEBHOOK_TOKEN) -> str:
    signature = RequestValidator(token).compute_signature(WEBHOOK_URL, params)
    assert isinstance(signature, str)
    return signature


def test_valid_signature_returns_204_and_enqueues(client: TestClient, redis_client: Redis) -> None:
    response = client.post(
        "/webhooks/twilio/status",
        data=PARAMS,
        headers={"X-Twilio-Signature": _signature(PARAMS)},
    )
    assert response.status_code == 204
    assert redis_client.llen("events") == 1


def test_invalid_signature_returns_403_and_enqueues_nothing(
    client: TestClient, redis_client: Redis
) -> None:
    tampered = {**PARAMS, "MessageStatus": "failed"}  # signature computed for PARAMS
    response = client.post(
        "/webhooks/twilio/status",
        data=tampered,
        headers={"X-Twilio-Signature": _signature(PARAMS)},
    )
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"
    assert redis_client.llen("events") == 0


def test_missing_signature_header_returns_403(client: TestClient, redis_client: Redis) -> None:
    response = client.post("/webhooks/twilio/status", data=PARAMS)
    assert response.status_code == 403
    assert redis_client.llen("events") == 0


def test_signature_computed_with_wrong_token_is_rejected(
    client: TestClient, redis_client: Redis
) -> None:
    response = client.post(
        "/webhooks/twilio/status",
        data=PARAMS,
        headers={"X-Twilio-Signature": _signature(PARAMS, token="attacker-token")},
    )
    assert response.status_code == 403
    assert redis_client.llen("events") == 0
