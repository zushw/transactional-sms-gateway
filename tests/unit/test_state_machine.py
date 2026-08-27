from datetime import timedelta
from decimal import Decimal

import pytest

from sms.domain.errors import InvalidStateTransitionError
from sms.domain.model.message import Message, MessagePurpose, MessageStatus

from .helpers import NOW, build_message

LATER = NOW + timedelta(minutes=1)


class TestCreation:
    def test_created_without_schedule_is_queued(self) -> None:
        message = build_message()
        assert message.status is MessageStatus.QUEUED
        assert message.scheduled_at is None

    def test_created_with_schedule_is_held(self) -> None:
        message = build_message(scheduled_at=LATER)
        assert message.status is MessageStatus.HELD
        assert message.scheduled_at == LATER

    def test_cost_is_price_times_segments(self) -> None:
        message = build_message(body="a" * 161)  # 2 segments
        assert message.segment_count == 2
        assert message.estimated_cost_usd == Decimal("0.0158")


class TestInternalTransitions:
    def test_happy_path_queued_sending_sent(self) -> None:
        message = build_message()
        message.mark_sending(LATER)
        status_after_dispatch_start = message.status
        message.mark_sent("SM123", LATER)
        assert status_after_dispatch_start is MessageStatus.SENDING
        assert message.status is MessageStatus.SENT
        assert message.provider_sid == "SM123"
        assert message.sent_at == LATER

    def test_release_moves_held_to_queued(self) -> None:
        message = build_message(scheduled_at=LATER)
        message.release(LATER)
        assert message.status is MessageStatus.QUEUED

    def test_cancel_from_held_and_queued_is_terminal(self) -> None:
        held = build_message(scheduled_at=LATER)
        held.cancel(LATER)
        assert held.status is MessageStatus.CANCELED
        assert held.finalized_at == LATER

        queued = build_message()
        queued.cancel(LATER)
        assert queued.status is MessageStatus.CANCELED

    def test_transient_error_requeues_from_sending(self) -> None:
        message = build_message()
        message.mark_sending(LATER)
        message.requeue_for_retry(LATER)
        status_after_requeue = message.status
        # And the retried dispatch can go through the whole path again.
        message.mark_sending(LATER)
        message.mark_sent("SM123", LATER)
        assert status_after_requeue is MessageStatus.QUEUED
        assert message.status is MessageStatus.SENT

    def test_requeue_outside_sending_is_a_programmer_error(self) -> None:
        message = build_message()
        with pytest.raises(InvalidStateTransitionError):
            message.requeue_for_retry(LATER)

    def test_mark_failed_from_sending_records_error_code(self) -> None:
        message = build_message()
        message.mark_sending(LATER)
        message.mark_failed("30007", LATER)
        assert message.status is MessageStatus.FAILED
        assert message.provider_error_code == "30007"

    def test_mark_sent_without_sending_first_is_a_programmer_error(self) -> None:
        message = build_message()
        with pytest.raises(InvalidStateTransitionError):
            message.mark_sent("SM123", LATER)

    def test_release_of_a_queued_message_is_a_programmer_error(self) -> None:
        message = build_message()
        with pytest.raises(InvalidStateTransitionError):
            message.release(LATER)


class TestProviderStatusApplication:
    def _sent_message(self) -> Message:
        message = build_message()
        message.mark_sending(NOW)
        message.mark_sent("SM123", NOW)
        return message

    def test_sent_to_delivered_is_applied(self) -> None:
        message = self._sent_message()
        result = message.apply_provider_status(MessageStatus.DELIVERED, LATER)
        assert result.applied is True
        assert message.status is MessageStatus.DELIVERED
        assert message.finalized_at == LATER

    def test_sent_to_undelivered_records_carrier_error_code(self) -> None:
        message = self._sent_message()
        result = message.apply_provider_status(
            MessageStatus.UNDELIVERED, LATER, provider_error_code="30005"
        )
        assert result.applied is True
        assert message.provider_error_code == "30005"

    def test_duplicate_report_is_ignored(self) -> None:
        message = self._sent_message()
        message.apply_provider_status(MessageStatus.DELIVERED, LATER)
        result = message.apply_provider_status(MessageStatus.DELIVERED, LATER)
        assert result.applied is False
        assert result.reason == "duplicate"

    def test_retroactive_report_after_terminal_state_is_ignored(self) -> None:
        message = self._sent_message()
        message.apply_provider_status(MessageStatus.DELIVERED, LATER)
        result = message.apply_provider_status(MessageStatus.UNDELIVERED, LATER)
        assert result.applied is False
        assert result.reason == "retroactive"
        assert message.status is MessageStatus.DELIVERED

    def test_report_for_a_message_not_yet_sent_is_ignored(self) -> None:
        message = build_message()
        result = message.apply_provider_status(MessageStatus.DELIVERED, LATER)
        assert result.applied is False
        assert result.reason == "invalid_transition"
        assert message.status is MessageStatus.QUEUED

    def test_provider_cannot_drive_internal_statuses(self) -> None:
        message = self._sent_message()
        result = message.apply_provider_status(MessageStatus.SENDING, LATER)
        assert result.applied is False
        assert result.reason == "not_a_provider_target_status"


class TestMessagePurpose:
    def test_a_message_is_transactional_unless_said_otherwise(self) -> None:
        # The default has to be the *restrictive* one: a caller path that forgets to pass a
        # purpose must land under the consent gate, never outside it.
        assert build_message().purpose is MessagePurpose.TRANSACTIONAL

    def test_a_verification_carries_its_purpose(self) -> None:
        message = build_message(purpose=MessagePurpose.VERIFICATION)
        assert message.purpose is MessagePurpose.VERIFICATION

    def test_purpose_stays_out_of_the_request_fingerprint(self) -> None:
        """The fingerprint is compared against the value *persisted* with older messages.

        Adding a key to the canonical JSON would make every replay of a key issued before the
        deploy answer 409 instead of 200 — a break with no upside, since a verification body
        differs from a transactional one anyway.
        """
        import inspect

        from sms.application import send_message as send_message_module

        source = inspect.getsource(send_message_module._fingerprint)
        assert "purpose" not in source
        # Pin the canary too, so this does not pass by finding nothing after a rename.
        assert '"urgent": urgent,' in source
