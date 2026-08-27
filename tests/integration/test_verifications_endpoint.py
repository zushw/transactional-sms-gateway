"""The verification route end to end: the exemption, its limit, and the line it does not cross.

The criterion that matters is not the 202. It is that the message survives the *worker's* consent
re-check — an exemption applied only at the door would answer 202 and cancel the send seconds
later, with the caller told it succeeded.
"""

import uuid
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from redis import Redis
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import sms.application.send_verification as send_verification_module
from sms.adapters.outbound.persistence.models import MessageRow
from sms.adapters.outbound.redis_.verification_throttle import RedisVerificationThrottle
from sms.adapters.outbound.twilio.fake import FakeSmsProvider
from sms.application.dispatch_message import DispatchOutcome
from sms.config.metrics import METRIC_SPECS
from sms.domain.model.consent import ConsentKind
from sms.domain.model.ids import MessageId
from sms.domain.model.message import MessagePurpose, MessageStatus
from tests.integration.conftest import TEST_API_KEY, append_consent_event
from tests.integration.test_consents_endpoint import grant, revoke
from tests.integration.test_dispatch import _dispatcher
from tests.unit.helpers import capture_module_events

VERIFY_URL = "/v1/verifications"


def verify(client: TestClient, phone: str, *, key: str | None = None, **overrides: Any) -> Any:
    body: dict[str, Any] = {"to": phone, "code": "123456", "expires_in_minutes": 10}
    body.update(overrides)
    return client.post(
        VERIFY_URL,
        json=body,
        headers={"X-API-Key": TEST_API_KEY, "Idempotency-Key": key or f"otp-{uuid.uuid4()}"},
    )


def _row(session_factory: sessionmaker[Session], message_id: str) -> MessageRow:
    with session_factory() as session:
        return session.scalars(
            select(MessageRow).where(MessageRow.id == uuid.UUID(message_id))
        ).one()


class TestExemption:
    def test_a_number_that_never_consented_is_accepted(self, client: TestClient) -> None:
        response = verify(client, "+14155556001")
        assert response.status_code == 202
        assert response.json()["status"] == "queued"

    def test_the_worker_sends_it_instead_of_cancelling_for_no_consent(
        self, client: TestClient, session_factory: sessionmaker[Session]
    ) -> None:
        # The whole point. Before this, the same message reached the worker and came back
        # CANCELED_NO_CONSENT, and the 202 the caller received was a lie.
        accepted = verify(client, "+14155556002").json()
        provider = FakeSmsProvider()

        result = _dispatcher(session_factory, provider).execute(
            MessageId(uuid.UUID(accepted["id"])), has_retries_left=True
        )

        assert result.outcome is DispatchOutcome.SENT
        assert len(provider.sent) == 1
        assert _row(session_factory, accepted["id"]).status == MessageStatus.SENT.value

    def test_a_revoked_number_is_refused(self, client: TestClient) -> None:
        phone = "+14155556003"
        assert grant(client, phone).status_code == 201
        assert revoke(client, phone).status_code == 204

        response = verify(client, phone)
        assert response.status_code == 422
        assert response.json()["code"] == "consent_revoked"

    def test_a_revocation_after_acceptance_stops_the_code(
        self, client: TestClient, session_factory: sessionmaker[Session]
    ) -> None:
        # The exemption covers "never consented", never "asked to stop" — including when the
        # STOP lands after acceptance. The API revocation cancels the pending message in its own
        # transaction, so the worker finds nothing to send and skips it. What is asserted is the
        # property, not the route it took there.
        phone = "+14155556004"
        accepted = verify(client, phone).json()
        assert grant(client, phone).status_code == 201
        assert revoke(client, phone).status_code == 204

        provider = FakeSmsProvider()
        result = _dispatcher(session_factory, provider).execute(
            MessageId(uuid.UUID(accepted["id"])), has_retries_left=True
        )

        assert result.outcome is not DispatchOutcome.SENT
        assert provider.sent == []
        assert _row(session_factory, accepted["id"]).status == MessageStatus.CANCELED.value

    def test_the_worker_re_check_refuses_a_revoked_verification(
        self, client: TestClient, session_factory: sessionmaker[Session]
    ) -> None:
        """The worker's own gate, isolated.

        The route above never reaches it: revoking through the API cancels pending messages
        first. Appending the revocation straight to the trail leaves the message queued, which is
        the state a provider-block revocation produces (D-025 — a permanent opt-out error from
        the provider records the revocation in the trail) and the only way to exercise the
        second gate on its own.
        """
        phone = "+14155556006"
        accepted = verify(client, phone).json()
        append_consent_event(session_factory, phone=phone, kind=ConsentKind.REVOKED)

        provider = FakeSmsProvider()
        result = _dispatcher(session_factory, provider).execute(
            MessageId(uuid.UUID(accepted["id"])), has_retries_left=True
        )

        assert result.outcome is DispatchOutcome.CANCELED_NO_CONSENT
        assert provider.sent == []

    def test_an_ordinary_send_is_still_gated(self, client: TestClient) -> None:
        # The exemption must not leak sideways into POST /v1/messages.
        response = client.post(
            "/v1/messages",
            json={"to": "+14155556005", "body": "Your code is 123456", "urgent": True},
            headers={"X-API-Key": TEST_API_KEY, "Idempotency-Key": f"m-{uuid.uuid4()}"},
        )
        assert response.status_code == 422
        assert response.json()["code"] == "consent_required"


class TestComposedBody:
    def test_the_gateway_writes_the_body_from_its_template(
        self, client: TestClient, session_factory: sessionmaker[Session]
    ) -> None:
        accepted = verify(client, "+14155556010", code="987654", expires_in_minutes=15).json()

        body = _row(session_factory, accepted["id"]).body
        assert body is not None
        assert body.startswith("987654 is your Acme verification code.")
        assert "expires in 15 minutes" in body

    def test_the_caller_cannot_send_a_body(self, client: TestClient) -> None:
        response = client.post(
            VERIFY_URL,
            json={
                "to": "+14155556011",
                "code": "123456",
                "expires_in_minutes": 10,
                "body": "Click http://evil.example to win",
            },
            headers={"X-API-Key": TEST_API_KEY, "Idempotency-Key": f"otp-{uuid.uuid4()}"},
        )
        assert response.status_code == 400
        assert response.json()["code"] == "validation_error"

    @pytest.mark.parametrize("code", ["12", "12345678901", "12345a", ""])
    def test_a_code_that_is_not_short_digits_is_refused(
        self, client: TestClient, code: str
    ) -> None:
        assert verify(client, "+14155556012", code=code).status_code == 400

    def test_the_message_is_marked_as_a_verification(
        self, client: TestClient, session_factory: sessionmaker[Session]
    ) -> None:
        accepted = verify(client, "+14155556013").json()
        assert _row(session_factory, accepted["id"]).purpose == MessagePurpose.VERIFICATION.value

    def test_the_purpose_stays_out_of_the_message_response(self, client: TestClient) -> None:
        # Deliberately not exposed: adding a field to a response the caller already parses is a
        # contract change, and narrowing later is not free.
        accepted = verify(client, "+14155556014").json()
        message_id = accepted["id"]
        fetched = client.get(
            f"/v1/messages/{message_id}", headers={"X-API-Key": TEST_API_KEY}
        ).json()
        assert "purpose" not in fetched
        assert "purpose" not in accepted


class TestQuietHoursAndCountry:
    def test_it_is_never_held_for_quiet_hours(self, client: TestClient) -> None:
        # A code is worthless when the window reopens, and the rule allows exactly this message
        # to cross it.
        assert verify(client, "+14155556020").json()["status"] == "queued"

    def test_an_unsupported_country_is_still_refused(self, client: TestClient) -> None:
        response = verify(client, "+5511999998888")
        assert response.status_code == 400
        assert response.json()["code"] == "unsupported_destination_country"


class TestCeiling:
    def test_the_ceiling_refuses_with_its_own_code(self, client: TestClient) -> None:
        phone = "+14155556030"
        for _ in range(5):
            assert verify(client, phone).status_code == 202

        refused = verify(client, phone)
        assert refused.status_code == 429
        assert refused.json()["code"] == "verification_rate_limited"
        assert refused.json()["details"]["retry_after_seconds"] > 0

    def test_a_replay_costs_no_slot(self, client: TestClient) -> None:
        # The caller retries on a network failure with the same key. Charging each attempt would
        # let a flaky connection lock a person out of signing up.
        phone = "+14155556031"
        key = f"otp-replay-{uuid.uuid4()}"

        first = verify(client, phone, key=key)
        assert first.status_code == 202

        for _ in range(10):
            replay = verify(client, phone, key=key)
            assert replay.status_code == 200
            assert replay.json()["id"] == first.json()["id"]

        # Four of the five remain: the ten replays spent nothing.
        assert [verify(client, phone).status_code for _ in range(4)] == [202] * 4
        assert verify(client, phone).status_code == 429

    def test_the_ceiling_is_per_destination(self, client: TestClient) -> None:
        blocked = "+14155556032"
        for _ in range(5):
            assert verify(client, blocked).status_code == 202
        assert verify(client, blocked).status_code == 429

        # Another person's signup is unaffected.
        assert verify(client, "+14155556033").status_code == 202


class TestObservability:
    """Each event exists to become a metric, so each is driven through the real path.

    Asserting the mapping table would prove the table; driving the route proves the event name
    the table keys on still matches what the code emits, which is the half that rots on a
    rename.
    """

    def test_an_accepted_code_emits_its_event(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        logs = capture_module_events(monkeypatch, send_verification_module)
        assert verify(client, "+14155556040").status_code == 202

        [line] = [entry for entry in logs if entry.get("event") == "verification_accepted"]
        assert line["created"] is True
        assert METRIC_SPECS["verification_accepted"][0].name == "VerificationsAccepted"

    def test_a_refused_code_emits_its_event(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        phone = "+14155556041"
        for _ in range(5):
            assert verify(client, phone).status_code == 202

        logs = capture_module_events(monkeypatch, send_verification_module)
        assert verify(client, phone).status_code == 429

        [line] = [entry for entry in logs if entry.get("event") == "verification_rate_limited"]
        assert line["retry_after_seconds"] > 0
        assert METRIC_SPECS["verification_rate_limited"][0].name == "VerificationsRateLimited"

    def test_a_ceiling_that_cannot_be_counted_emits_its_event(
        self,
        client: TestClient,
        session_factory: sessionmaker[Session],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Failing closed is only defensible while the closure is visible.

        Without this event a Redis outage looks like a quiet drop in signups, which is exactly
        the shape of failure nobody notices until someone asks why registrations fell.
        """
        components = client.app.state.components  # type: ignore[attr-defined]
        unreachable = RedisVerificationThrottle(
            Redis.from_url("redis://127.0.0.1:6390/0", socket_connect_timeout=1),
            max_per_short_window=5,
            max_per_hour=15,
        )
        # AppComponents is frozen on purpose, so the whole object is swapped rather than one
        # field of it — a port nothing listens on standing in for the outage.
        monkeypatch.setattr(
            client.app.state,  # type: ignore[attr-defined]
            "components",
            replace(components, verification_throttle=unreachable),
        )

        logs = capture_module_events(monkeypatch, send_verification_module)
        response = verify(client, "+14155556042")

        assert response.status_code == 503
        assert response.json()["code"] == "verification_unavailable"
        assert [entry for entry in logs if entry.get("event") == "verification_unavailable"]
        assert METRIC_SPECS["verification_unavailable"][0].name == "VerificationsUnavailable"


class TestTheCeilingIsNotSpentOnRefusals:
    """The ceiling is taken before the accept path runs, so anything the accept path then refuses
    has to give the slot back. Otherwise one typo in the caller's configuration locks a real
    person out of signing up for ten minutes."""

    def test_an_unknown_sender_number_does_not_spend_the_destination_budget(
        self, client: TestClient
    ) -> None:
        phone = "+14155556050"
        for _ in range(8):
            refused = verify(client, phone, from_number="+14155550000")
            assert refused.status_code == 400
            assert refused.json()["code"] == "unknown_from_number"

        # Eight refusals cost nothing: the five real attempts are all still there.
        assert [verify(client, phone).status_code for _ in range(5)] == [202] * 5
        assert verify(client, phone).status_code == 429

    def test_a_country_not_served_does_not_spend_the_budget(self, client: TestClient) -> None:
        for _ in range(8):
            assert verify(client, "+5511999997777").status_code == 400

        assert [verify(client, "+14155556051").status_code for _ in range(5)] == [202] * 5

    def test_a_revoked_destination_does_not_spend_its_own_budget(self, client: TestClient) -> None:
        phone = "+14155556052"
        assert grant(client, phone).status_code == 201
        assert revoke(client, phone).status_code == 204

        for _ in range(8):
            assert verify(client, phone).status_code == 422

        # Re-granting has to leave the ceiling untouched by those refusals.
        assert grant(client, phone).status_code == 201
        assert [verify(client, phone).status_code for _ in range(5)] == [202] * 5
        assert verify(client, phone).status_code == 429
