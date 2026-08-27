"""Consent lifecycle through the public API: grant, gate enforcement, revocation with
immediate effect (including canceling held messages), and re-grant."""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import sms.application.get_consent as get_consent_module
import sms.application.register_consent as register_consent_module
from sms.adapters.outbound.persistence.models import ConsentEventRow
from sms.application.get_consent import TRAIL_LIMIT
from tests.integration.conftest import TEST_API_KEY, TEST_SERVICE
from tests.integration.test_send_endpoint import closed_window_zone, post_message
from tests.unit.helpers import capture_module_events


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


class TestConsentSubject:
    """Who consented, alongside which service reported it (migration 0004)."""

    def _grant_with_subject(self, client: TestClient, phone: str, **overrides: Any) -> Any:
        body: dict[str, Any] = {
            "phone_number": phone,
            "consent_text": "I agree to receive OTP codes",
            "subject_ref": "user:12345",
            "subject_ip": "203.0.113.7",
            "subject_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        }
        body.update(overrides)
        return client.post("/v1/consents", json=body, headers={"X-API-Key": TEST_API_KEY})

    def test_subject_is_accepted_and_persisted(
        self, client: TestClient, session_factory: sessionmaker[Session]
    ) -> None:
        # Before 0004 these three fields hit extra="forbid" and the whole request came back 422,
        # which would have failed a caller's very first consent registration.
        response = self._grant_with_subject(client, "+14155552690")
        assert response.status_code == 201

        with session_factory() as session:
            row = session.scalars(
                select(ConsentEventRow).where(ConsentEventRow.phone_number == "+14155552690")
            ).one()
            assert row.subject_ref == "user:12345"
            assert row.subject_ip == "203.0.113.7"
            assert row.subject_user_agent == "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"

    def test_grant_without_a_subject_is_still_accepted(
        self, client: TestClient, session_factory: sessionmaker[Session]
    ) -> None:
        assert grant(client, "+14155552691").status_code == 201

        with session_factory() as session:
            row = session.scalars(
                select(ConsentEventRow).where(ConsentEventRow.phone_number == "+14155552691")
            ).one()
            assert (row.subject_ref, row.subject_ip, row.subject_user_agent) == (None, None, None)

    @pytest.mark.parametrize(
        "chain",
        [
            # A two-hop chain is 25 characters. It fits inside the 45 a single IPv6 address
            # needs, so a length check accepts it and the trail ends up holding something that
            # is not an address. This case is the reason the field is validated, not measured.
            "203.0.113.7, 198.51.100.4",
            ", ".join(["203.0.113.7", "198.51.100.4", "192.0.2.11", "203.0.113.200"]),
        ],
    )
    def test_a_forwarded_for_chain_is_rejected_at_any_length(
        self, client: TestClient, chain: str
    ) -> None:
        response = self._grant_with_subject(client, "+14155552692", subject_ip=chain)
        # 400, not 422: this repo maps every request-validation failure to the single error
        # contract with code "validation_error".
        assert response.status_code == 400
        assert response.json()["code"] == "validation_error"
        # And the rejected value does not come back — the handler excludes "input" from the
        # error payload, which is what keeps an address out of the caller's own logs.
        assert chain not in response.text

    @pytest.mark.parametrize("not_an_address", ["unknown", "localhost", "203.0.113.999", "-"])
    def test_a_value_that_is_not_an_address_is_rejected(
        self, client: TestClient, not_an_address: str
    ) -> None:
        # Placeholders are the quiet failure mode: they fit any length rule and read as data
        # until someone needs the column to be evidence.
        response = self._grant_with_subject(client, "+14155552696", subject_ip=not_an_address)
        assert response.status_code == 400
        assert response.json()["code"] == "validation_error"

    def test_an_address_is_stored_in_its_canonical_form(
        self, client: TestClient, session_factory: sessionmaker[Session]
    ) -> None:
        # Validation parses, so what lands in the column is the canonical rendering rather than
        # whatever spelling the caller used. Two records of the same address then compare equal.
        response = self._grant_with_subject(
            client, "+14155552697", subject_ip="2001:0db8:0000:0000:0000:0000:0000:0001"
        )
        assert response.status_code == 201

        with session_factory() as session:
            row = session.scalars(
                select(ConsentEventRow).where(ConsentEventRow.phone_number == "+14155552697")
            ).one()
            assert row.subject_ip == "2001:db8::1"

    def test_the_subject_never_reaches_the_log(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The masking processor knows how to mask an E.164 number and nothing else, so an IP or
        # a user-agent reaching a log line would be there in clear.
        logs = capture_module_events(monkeypatch, register_consent_module)
        assert self._grant_with_subject(client, "+14155552693").status_code == 201

        granted = [line for line in logs if line.get("event") == "consent_granted"]
        assert len(granted) == 1
        rendered = repr(granted[0])
        assert "203.0.113.7" not in rendered
        assert "Mozilla" not in rendered
        assert "user:12345" not in rendered

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_a_blank_subject_is_rejected_rather_than_stored(
        self, client: TestClient, blank: str
    ) -> None:
        # Without this, "" and "   " persist as non-NULL and "no subject" gets two
        # representations, so the query looking for events that carry one finds events that
        # do not.
        response = self._grant_with_subject(client, "+14155552694", subject_ref=blank)
        assert response.status_code == 400
        assert response.json()["code"] == "validation_error"

    def test_surrounding_whitespace_is_stripped_before_storing(
        self, client: TestClient, session_factory: sessionmaker[Session]
    ) -> None:
        response = self._grant_with_subject(
            client, "+14155552695", subject_ref="  user:12345  ", subject_ip=" 203.0.113.7 "
        )
        assert response.status_code == 201

        with session_factory() as session:
            row = session.scalars(
                select(ConsentEventRow).where(ConsentEventRow.phone_number == "+14155552695")
            ).one()
            assert row.subject_ref == "user:12345"
            assert row.subject_ip == "203.0.113.7"

    @pytest.mark.parametrize(
        ("spelling", "stored"),
        [
            # A node with no proxy in front of it reports the mapped form. It is the same
            # address as the dotted one (RFC 4291 §2.5.5.2), so both have to land identically —
            # otherwise the same person reaching us through two paths produces two values that
            # never compare equal, and the canonical form buys nothing.
            ("::ffff:203.0.113.7", "203.0.113.7"),
            ("::ffff:cb00:7107", "203.0.113.7"),
            ("203.0.113.7", "203.0.113.7"),
        ],
    )
    def test_an_ipv4_mapped_address_is_stored_unmapped(
        self,
        client: TestClient,
        session_factory: sessionmaker[Session],
        spelling: str,
        stored: str,
    ) -> None:
        phone = f"+1415555{abs(hash(spelling)) % 10000:04d}"
        assert self._grant_with_subject(client, phone, subject_ip=spelling).status_code == 201

        with session_factory() as session:
            row = session.scalars(
                select(ConsentEventRow).where(ConsentEventRow.phone_number == phone)
            ).one()
            assert row.subject_ip == stored


class TestConsentSubjectNullability:
    """An explicit null is the same as an absent field — pinned because a caller builds the body
    with all three keys always present, filling null where it has no value."""

    def _post(self, client: TestClient, phone: str, **subject: Any) -> Any:
        body: dict[str, Any] = {
            "phone_number": phone,
            "consent_text": "I agree to receive OTP codes",
            **subject,
        }
        return client.post("/v1/consents", json=body, headers={"X-API-Key": TEST_API_KEY})

    def test_all_three_explicitly_null_is_accepted(
        self, client: TestClient, session_factory: sessionmaker[Session]
    ) -> None:
        response = self._post(
            client,
            "+14155552710",
            subject_ref=None,
            subject_ip=None,
            subject_user_agent=None,
        )
        assert response.status_code == 201

        with session_factory() as session:
            row = session.scalars(
                select(ConsentEventRow).where(ConsentEventRow.phone_number == "+14155552710")
            ).one()
            assert (row.subject_ref, row.subject_ip, row.subject_user_agent) == (None, None, None)

    def test_a_partial_subject_with_nulls_is_accepted(
        self, client: TestClient, session_factory: sessionmaker[Session]
    ) -> None:
        # The shape of a consent path outside a web request: the caller knows who, but has no HTTP
        # request in hand, so there is no address and no user-agent to report.
        response = self._post(
            client,
            "+14155552711",
            subject_ref="user:42",
            subject_ip=None,
            subject_user_agent=None,
        )
        assert response.status_code == 201

        with session_factory() as session:
            row = session.scalars(
                select(ConsentEventRow).where(ConsentEventRow.phone_number == "+14155552711")
            ).one()
            assert row.subject_ref == "user:42"
            assert (row.subject_ip, row.subject_user_agent) == (None, None)

    def test_null_and_omitted_are_indistinguishable_once_stored(
        self, client: TestClient, session_factory: sessionmaker[Session]
    ) -> None:
        assert self._post(client, "+14155552712", subject_ip=None).status_code == 201
        assert self._post(client, "+14155552713").status_code == 201

        with session_factory() as session:
            rows = {
                row.phone_number: row
                for row in session.scalars(
                    select(ConsentEventRow).where(
                        ConsentEventRow.phone_number.in_(["+14155552712", "+14155552713"])
                    )
                )
            }
        assert rows["+14155552712"].subject_ip is rows["+14155552713"].subject_ip is None

    def test_an_empty_string_is_still_not_a_null(self, client: TestClient) -> None:
        # The distinction the caller has to keep: null means "no value", "" means "a value that
        # happens to be empty", and the second is a bug worth surfacing rather than storing.
        response = self._post(client, "+14155552714", subject_ref="")
        assert response.status_code == 400
        assert response.json()["code"] == "validation_error"


def lookup(client: TestClient, phone: str, **params: Any) -> Any:
    return client.get(f"/v1/consents/{phone}", params=params, headers={"X-API-Key": TEST_API_KEY})


class TestConsentLookup:
    def test_a_number_with_no_trail_is_none_with_200(self, client: TestClient) -> None:
        # Not a 404: the resource is the consent state of a number, and that always exists.
        response = lookup(client, "+14155554001")
        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "none"
        assert payload["occurred_at"] is None
        assert payload["phone_number"] == "+14155554001"

    def test_status_follows_the_latest_event(self, client: TestClient) -> None:
        phone = "+14155554002"
        assert grant(client, phone).status_code == 201
        assert lookup(client, phone).json()["status"] == "granted"

        assert revoke(client, phone).status_code == 204
        assert lookup(client, phone).json()["status"] == "revoked"

        assert grant(client, phone).status_code == 201
        assert lookup(client, phone).json()["status"] == "granted"

    def test_the_trail_is_absent_unless_asked_for(self, client: TestClient) -> None:
        phone = "+14155554003"
        assert grant(client, phone).status_code == 201
        # null means "not requested" and is a different answer from [] — see the schema.
        assert lookup(client, phone).json()["trail"] is None

    def test_the_trail_comes_newest_first_when_asked_for(self, client: TestClient) -> None:
        phone = "+14155554004"
        assert grant(client, phone).status_code == 201
        assert revoke(client, phone).status_code == 204

        trail = lookup(client, phone, include_trail="true").json()["trail"]
        assert [event["kind"] for event in trail] == ["revoked", "granted"]
        assert [event["channel"] for event in trail] == ["api", "api"]

    def test_an_asked_for_trail_of_a_number_with_no_events_is_empty_not_null(
        self, client: TestClient
    ) -> None:
        payload = lookup(client, "+14155554005", include_trail="true").json()
        assert payload["trail"] == []
        assert payload["status"] == "none"

    def test_the_trail_never_carries_the_text_or_the_subject(self, client: TestClient) -> None:
        # The payload is metadata only: every key in this gateway has the same authority, so an
        # address or a user-agent here would be personal data handed to any calling service.
        phone = "+14155554006"
        response = client.post(
            "/v1/consents",
            json={
                "phone_number": phone,
                "consent_text": "I agree to receive OTP codes",
                "subject_ref": "user:42",
                "subject_ip": "203.0.113.7",
                "subject_user_agent": "Mozilla/5.0",
            },
            headers={"X-API-Key": TEST_API_KEY},
        )
        assert response.status_code == 201

        body = lookup(client, phone, include_trail="true").text
        assert "203.0.113.7" not in body
        assert "Mozilla" not in body
        assert "user:42" not in body
        assert "I agree to receive OTP codes" not in body

    def test_status_and_trail_cannot_disagree(self, client: TestClient) -> None:
        # Both come from one ordered read; the head of the trail is the status by construction.
        phone = "+14155554007"
        assert grant(client, phone).status_code == 201
        assert revoke(client, phone).status_code == 204

        payload = lookup(client, phone, include_trail="true").json()
        assert payload["status"] == payload["trail"][0]["kind"]
        assert payload["occurred_at"] == payload["trail"][0]["occurred_at"]

    def test_an_invalid_number_is_rejected(self, client: TestClient) -> None:
        response = lookup(client, "not-a-phone")
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_phone_number"

    def test_requires_auth(self, client: TestClient) -> None:
        assert client.get("/v1/consents/+14155554008").status_code == 401

    def test_a_trail_longer_than_the_cap_says_it_was_truncated(self, client: TestClient) -> None:
        # RegisterConsent does not deduplicate, so a caller re-affirming consent per login walks
        # past the cap. What falls off is the *oldest* event -- the original opt-in grant, which
        # is the one a contestation asks for -- so a truncated trail must not look complete.
        phone = "+14155554010"
        for _ in range(TRAIL_LIMIT + 3):
            assert grant(client, phone).status_code == 201

        payload = lookup(client, phone, include_trail="true").json()
        assert payload["truncated"] is True
        assert len(payload["trail"]) == TRAIL_LIMIT

    def test_a_short_trail_is_not_marked_truncated(self, client: TestClient) -> None:
        phone = "+14155554011"
        assert grant(client, phone).status_code == 201
        assert lookup(client, phone, include_trail="true").json()["truncated"] is False

    def test_truncated_is_false_when_the_trail_was_not_requested(self, client: TestClient) -> None:
        phone = "+14155554012"
        assert grant(client, phone).status_code == 201
        payload = lookup(client, phone).json()
        assert payload["trail"] is None
        assert payload["truncated"] is False

    def test_the_read_is_recorded_with_who_made_it(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The write paths log an actor; without this the read is the only way to learn a number's
        # consent state that leaves no trace at all.
        logs = capture_module_events(monkeypatch, get_consent_module)
        assert lookup(client, "+14155554013").status_code == 200

        [line] = [entry for entry in logs if entry.get("event") == "consent_read"]
        assert line["actor"] == TEST_SERVICE
        assert line["status"] == "none"
        assert line["include_trail"] is False
        # Not asserted here: that the number comes out masked. capture_module_events swaps in a
        # logger with its own processor chain, which does not carry the PII mask, so an assertion
        # about masking in this harness would be about the harness. The mask over this field is
        # pinned in tests/unit/test_logging_masking.py, where the processor is called directly.
        assert line["phone"] == "+14155554013"
