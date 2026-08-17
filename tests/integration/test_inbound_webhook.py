"""Inbound webhook endpoint: same signature discipline as the DLR webhook."""

from fastapi.testclient import TestClient
from redis import Redis
from twilio.request_validator import RequestValidator

from tests.integration.conftest import TEST_WEBHOOK_TOKEN

WEBHOOK_URL = "http://testserver/webhooks/twilio/inbound"

PARAMS = {
    "MessageSid": "SMinbound01",
    "From": "+14155552671",
    "To": "+14155552672",
    "Body": "STOP",
}


def _signature(params: dict[str, str]) -> str:
    signature = RequestValidator(TEST_WEBHOOK_TOKEN).compute_signature(WEBHOOK_URL, params)
    assert isinstance(signature, str)
    return signature


def test_valid_signature_returns_204_and_enqueues(client: TestClient, redis_client: Redis) -> None:
    response = client.post(
        "/webhooks/twilio/inbound",
        data=PARAMS,
        headers={"X-Twilio-Signature": _signature(PARAMS)},
    )
    assert response.status_code == 204
    assert redis_client.llen("events") == 1


def test_invalid_signature_returns_403_and_enqueues_nothing(
    client: TestClient, redis_client: Redis
) -> None:
    response = client.post("/webhooks/twilio/inbound", data=PARAMS)
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"
    assert redis_client.llen("events") == 0
