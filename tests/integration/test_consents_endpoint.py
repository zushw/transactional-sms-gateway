"""Consent lifecycle through the public API: grant, gate enforcement, revocation with
immediate effect (including canceling held messages), and re-grant."""

import uuid
from typing import Any

from fastapi.testclient import TestClient

from tests.integration.conftest import TEST_API_KEY
from tests.integration.test_send_endpoint import closed_window_zone, post_message


def grant(client: TestClient, phone: str) -> Any:
    return client.post(
        "/v1/consents",
        json={"phone_number": phone, "consent_text": "I agree to receive OTP codes"},
        headers={"X-API-Key": TEST_API_KEY},
    )


def revoke(client: TestClient, phone: str) -> Any:
    return client.delete(f"/v1/consents/{phone}", headers={"X-API-Key": TEST_API_KEY})


def send(client: TestClient, phone: str, **overrides: Any) -> Any:
    body: dict[str, Any] = {"to": phone, "body": "Your code is 123456", "urgent": True}
    body.update(overrides)
    return post_message(client, key=f"k-{uuid.uuid4()}", body=body)


class TestRegister:
    def test_grant_returns_the_audit_record(self, client: TestClient) -> None:
        response = grant(client, "+14155553001")
        assert response.status_code == 201
        payload = response.json()
        assert payload["phone_number"] == "+14155553001"
        assert payload["status"] == "granted"
        assert payload["occurred_at"] is not None

    def test_requires_auth(self, client: TestClient) -> None:
        response = client.post(
            "/v1/consents",
            json={"phone_number": "+14155553001", "consent_text": "x"},
        )
        assert response.status_code == 401

    def test_invalid_phone_is_rejected(self, client: TestClient) -> None:
        response = grant(client, "not-a-phone")
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_phone_number"

    def test_empty_consent_text_is_rejected(self, client: TestClient) -> None:
        response = client.post(
            "/v1/consents",
            json={"phone_number": "+14155553001", "consent_text": ""},
            headers={"X-API-Key": TEST_API_KEY},
        )
        assert response.status_code == 400
        assert response.json()["code"] == "validation_error"


class TestGate:
    def test_send_without_consent_fails_explicitly(self, client: TestClient) -> None:
        response = send(client, "+14155553002")
        assert response.status_code == 422
        assert response.json()["code"] == "consent_required"

    def test_send_after_grant_succeeds(self, client: TestClient) -> None:
        assert grant(client, "+14155553003").status_code == 201
        assert send(client, "+14155553003").status_code == 202

    def test_send_after_revocation_fails_explicitly(self, client: TestClient) -> None:
        assert grant(client, "+14155553004").status_code == 201
        assert revoke(client, "+14155553004").status_code == 204
        response = send(client, "+14155553004")
        assert response.status_code == 422
        assert response.json()["code"] == "consent_revoked"

    def test_regrant_after_revocation_reenables_sending(self, client: TestClient) -> None:
        phone = "+14155553005"
        assert grant(client, phone).status_code == 201
        assert revoke(client, phone).status_code == 204
        assert grant(client, phone).status_code == 201
        assert send(client, phone).status_code == 202


class TestRevocationCancelsPending:
    def test_held_message_is_canceled_by_revocation(self, client: TestClient) -> None:
        phone = "+14155553006"
        assert grant(client, phone).status_code == 201
        held = send(client, phone, urgent=False, recipient_timezone=closed_window_zone()).json()
        assert held["status"] == "held"

        assert revoke(client, phone).status_code == 204

        message = client.get(
            f"/v1/messages/{held['id']}", headers={"X-API-Key": TEST_API_KEY}
        ).json()
        assert message["status"] == "canceled"
        assert message["finalized_at"] is not None
