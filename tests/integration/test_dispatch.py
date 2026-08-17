"""Dispatch use case against real Postgres + FakeSmsProvider: happy path, permanent vs
transient provider errors, retries exhausted and the crash guard."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from sms.adapters.outbound.persistence.models import ConsentEventRow
from sms.adapters.outbound.persistence.uow import SqlAlchemyUnitOfWork
from sms.adapters.outbound.twilio.fake import FakeSmsProvider
from sms.application.dispatch_message import (
    AUTO_REPLY_REQUESTER,
    DispatchMessage,
    DispatchOutcome,
)
from sms.application.revoke_consent import RevokeConsent
from sms.domain.errors import PermanentProviderError, TransientProviderError
from sms.domain.model.consent import ConsentChannel, ConsentKind, ConsentStatus
from sms.domain.model.ids import MessageId
from sms.domain.model.message import Message, MessageStatus
from sms.domain.model.phone import PhoneNumber
from sms.domain.ports.rate_limiter import AcquireResult, RateLimiter
from tests.integration.conftest import append_consent_event
from tests.unit.helpers import NOW, FixedClock, build_message


class AllowAllRateLimiter:
    def try_acquire(self, number: PhoneNumber) -> AcquireResult:
        return AcquireResult(allowed=True, retry_after_seconds=0.0)


class DenyingRateLimiter:
    def __init__(self, retry_after_seconds: float) -> None:
        self._retry_after = retry_after_seconds

    def try_acquire(self, number: PhoneNumber) -> AcquireResult:
        return AcquireResult(allowed=False, retry_after_seconds=self._retry_after)


@pytest.fixture(autouse=True)
def _granted_consent(session_factory: sessionmaker[Session]) -> None:
    """Dispatch re-checks consent; the default test recipient starts granted."""
    append_consent_event(session_factory)


def _dispatcher(
    session_factory: sessionmaker[Session],
    provider: FakeSmsProvider,
    rate_limiter: RateLimiter | None = None,
    clock: FixedClock | None = None,
) -> DispatchMessage:
    # Tests that assert on the consent trail pass a wall-clock-anchored clock: the current
    # status is the latest event by occurred_at, and the granted fixture uses real now.
    clock = clock if clock is not None else FixedClock(NOW + timedelta(seconds=1))
    return DispatchMessage(
        uow=SqlAlchemyUnitOfWork(session_factory),
        clock=clock,
        provider=provider,
        rate_limiter=rate_limiter if rate_limiter is not None else AllowAllRateLimiter(),
        # A distinct unit of work, exactly as the composition root wires it: the revocation
        # commits in its own transaction, after the failure.
        revoke_consent=RevokeConsent(uow=SqlAlchemyUnitOfWork(session_factory), clock=clock),
        provider_name="fake",
    )


def _persist(session_factory: sessionmaker[Session], message: Message) -> None:
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        uow.messages.add(message)
        uow.commit()


def _reload(session_factory: sessionmaker[Session], message_id: MessageId) -> Message:
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        message = uow.messages.get(message_id)
        assert message is not None
        return message


def test_queued_message_is_sent_and_sid_is_persisted(
    session_factory: sessionmaker[Session],
) -> None:
    provider = FakeSmsProvider()
    message = build_message()
    _persist(session_factory, message)

    result = _dispatcher(session_factory, provider).execute(message.id, has_retries_left=True)

    assert result.outcome is DispatchOutcome.SENT
    assert result.provider_sid is not None
    stored = _reload(session_factory, message.id)
    assert stored.status is MessageStatus.SENT
    assert stored.provider_sid == result.provider_sid
    assert [m.provider_sid for m in provider.sent] == [result.provider_sid]


def test_permanent_error_fails_the_message_without_retry(
    session_factory: sessionmaker[Session],
) -> None:
    provider = FakeSmsProvider()
    provider.queue_error(PermanentProviderError("carrier rejected", provider_error_code="30007"))
    message = build_message()
    _persist(session_factory, message)

    result = _dispatcher(session_factory, provider).execute(message.id, has_retries_left=True)

    assert result.outcome is DispatchOutcome.FAILED_PERMANENT
    stored = _reload(session_factory, message.id)
    assert stored.status is MessageStatus.FAILED
    assert stored.provider_error_code == "30007"
    assert provider.sent == []  # never retried


def test_transient_error_requeues_then_the_retry_succeeds(
    session_factory: sessionmaker[Session],
) -> None:
    provider = FakeSmsProvider()
    provider.queue_error(TransientProviderError("HTTP 503"))
    message = build_message()
    _persist(session_factory, message)
    dispatcher = _dispatcher(session_factory, provider)

    first = dispatcher.execute(message.id, has_retries_left=True)
    assert first.outcome is DispatchOutcome.RETRY_SCHEDULED
    assert _reload(session_factory, message.id).status is MessageStatus.QUEUED

    second = dispatcher.execute(message.id, has_retries_left=True)
    assert second.outcome is DispatchOutcome.SENT
    assert _reload(session_factory, message.id).status is MessageStatus.SENT
    assert len(provider.sent) == 1


def test_transient_error_with_retries_exhausted_fails_the_message(
    session_factory: sessionmaker[Session],
) -> None:
    provider = FakeSmsProvider()
    provider.queue_error(TransientProviderError("timeout"))
    message = build_message()
    _persist(session_factory, message)

    result = _dispatcher(session_factory, provider).execute(message.id, has_retries_left=False)

    assert result.outcome is DispatchOutcome.FAILED_RETRIES_EXHAUSTED
    stored = _reload(session_factory, message.id)
    assert stored.status is MessageStatus.FAILED
    assert stored.provider_error_code == "retries_exhausted"


def test_crash_guard_never_resends_a_message_stuck_in_sending(
    session_factory: sessionmaker[Session],
) -> None:
    provider = FakeSmsProvider()
    message = build_message()
    message.mark_sending(NOW)  # simulates a dispatch that crashed after this commit
    _persist(session_factory, message)

    result = _dispatcher(session_factory, provider).execute(message.id, has_retries_left=True)

    assert result.outcome is DispatchOutcome.SKIPPED
    assert provider.sent == []
    assert _reload(session_factory, message.id).status is MessageStatus.SENDING


def test_held_message_is_not_dispatched(session_factory: sessionmaker[Session]) -> None:
    provider = FakeSmsProvider()
    message = build_message(scheduled_at=NOW + timedelta(hours=2))
    _persist(session_factory, message)

    result = _dispatcher(session_factory, provider).execute(message.id, has_retries_left=True)

    assert result.outcome is DispatchOutcome.SKIPPED
    assert provider.sent == []


def test_unknown_message_reports_not_found(
    session_factory: sessionmaker[Session],
) -> None:
    result = _dispatcher(session_factory, FakeSmsProvider()).execute(
        MessageId.new(), has_retries_left=True
    )
    assert result.outcome is DispatchOutcome.NOT_FOUND


def test_rate_limited_dispatch_leaves_the_message_queued(
    session_factory: sessionmaker[Session],
) -> None:
    provider = FakeSmsProvider()
    message = build_message()
    _persist(session_factory, message)

    result = _dispatcher(
        session_factory, provider, rate_limiter=DenyingRateLimiter(retry_after_seconds=1.5)
    ).execute(message.id, has_retries_left=True)

    assert result.outcome is DispatchOutcome.RATE_LIMITED
    assert result.retry_after_seconds == 1.5
    assert provider.sent == []  # provider never called
    assert _reload(session_factory, message.id).status is MessageStatus.QUEUED


def test_consent_revoked_while_queued_cancels_instead_of_sending(
    session_factory: sessionmaker[Session],
) -> None:
    """Simulates a revocation that landed without canceling the message (race window):
    the dispatch re-check is the last line of defense and must cancel, never send."""
    provider = FakeSmsProvider()
    message = build_message()
    _persist(session_factory, message)
    append_consent_event(session_factory, kind=ConsentKind.REVOKED)

    result = _dispatcher(session_factory, provider).execute(message.id, has_retries_left=True)

    assert result.outcome is DispatchOutcome.CANCELED_NO_CONSENT
    assert provider.sent == []
    assert _reload(session_factory, message.id).status is MessageStatus.CANCELED


def test_auto_reply_is_sent_even_after_consent_revocation(
    session_factory: sessionmaker[Session],
) -> None:
    """Keyword auto-replies (HELP to an unknown number, START confirmation) are exempt from
    the consent gate (D-018) — they answer a user-initiated inbound message."""
    provider = FakeSmsProvider()
    reply = build_message(requester=AUTO_REPLY_REQUESTER, urgent=True)
    _persist(session_factory, reply)
    append_consent_event(session_factory, kind=ConsentKind.REVOKED)

    result = _dispatcher(session_factory, provider).execute(reply.id, has_retries_left=True)

    assert result.outcome is DispatchOutcome.SENT
    assert len(provider.sent) == 1
    assert _reload(session_factory, reply.id).status is MessageStatus.SENT


def _later_clock() -> FixedClock:
    """A clock ahead of the granted-consent fixture, which uses real wall-clock time."""
    return FixedClock(datetime.now(UTC) + timedelta(minutes=1))


def _consent_events(session_factory: sessionmaker[Session]) -> list[ConsentEventRow]:
    with session_factory() as session:
        stmt = select(ConsentEventRow).order_by(ConsentEventRow.occurred_at)
        return list(session.scalars(stmt))


def test_opt_out_error_revokes_consent_and_cancels_pending(
    session_factory: sessionmaker[Session],
) -> None:
    """D-025: the provider refused the send because the destination is opted out on its side.
    That is a STOP we never saw (AWS toll-free may not forward it; international sends have no
    inbound path at all), so the trail must record it — otherwise the consent gate keeps
    approving sends and the trail keeps claiming consent is active."""
    provider = FakeSmsProvider()
    provider.queue_error(
        PermanentProviderError(
            "blocked by recipient", provider_error_code="21610", recipient_opted_out=True
        )
    )
    message = build_message()
    _persist(session_factory, message)
    pending = build_message(idempotency_key="pending-after-block")
    _persist(session_factory, pending)

    result = _dispatcher(session_factory, provider, clock=_later_clock()).execute(
        message.id, has_retries_left=True
    )

    assert result.outcome is DispatchOutcome.FAILED_PERMANENT
    assert _reload(session_factory, message.id).status is MessageStatus.FAILED
    # The revocation cancels everything still waiting for the same number.
    assert _reload(session_factory, pending.id).status is MessageStatus.CANCELED

    revocations = [e for e in _consent_events(session_factory) if e.kind == ConsentKind.REVOKED]
    assert len(revocations) == 1
    assert revocations[0].channel == ConsentChannel.PROVIDER_BLOCK
    assert revocations[0].actor == "provider:fake"
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        assert uow.consents.current_status(message.to) is ConsentStatus.REVOKED


def test_blocked_auto_reply_never_revokes_consent(
    session_factory: sessionmaker[Session],
) -> None:
    """The dangerous case: a START confirmation is enqueued right after ProcessInboundMessage
    records a fresh GRANTED, while the provider's own opt-out list may still hold the number
    (AWS allows only one DeleteOptedOutNumber per 30 days). Revoking on that block would
    silently reverse the opt-in the user just made."""
    provider = FakeSmsProvider()
    provider.queue_error(
        PermanentProviderError(
            "blocked by recipient", provider_error_code="21610", recipient_opted_out=True
        )
    )
    confirmation = build_message(
        requester=AUTO_REPLY_REQUESTER, urgent=True, idempotency_key="start-confirmation"
    )
    _persist(session_factory, confirmation)

    result = _dispatcher(session_factory, provider, clock=_later_clock()).execute(
        confirmation.id, has_retries_left=True
    )

    assert result.outcome is DispatchOutcome.FAILED_PERMANENT
    assert [e for e in _consent_events(session_factory) if e.kind == ConsentKind.REVOKED] == []
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        assert uow.consents.current_status(confirmation.to) is ConsentStatus.GRANTED


def test_provider_block_revocation_is_appended_only_once(
    session_factory: sessionmaker[Session],
) -> None:
    """Guards ``skip_if_already_revoked`` directly. It cannot be reached twice through
    dispatch — after the first revocation the consent gate cancels every later message before
    the provider is called — so the duplication it prevents is the concurrent one: two workers
    blocked on the same number at the same time."""
    revoker = RevokeConsent(uow=SqlAlchemyUnitOfWork(session_factory), clock=_later_clock())
    kwargs = {
        "phone": "+14155552671",
        "actor": "provider:fake",
        "channel": ConsentChannel.PROVIDER_BLOCK,
        "skip_if_already_revoked": True,
    }

    revoker.execute(**kwargs)  # type: ignore[arg-type]
    revoker.execute(**kwargs)  # type: ignore[arg-type]

    revocations = [e for e in _consent_events(session_factory) if e.kind == ConsentKind.REVOKED]
    assert len(revocations) == 1


def test_permanent_error_other_than_opt_out_leaves_the_trail_untouched(
    session_factory: sessionmaker[Session],
) -> None:
    provider = FakeSmsProvider()
    provider.queue_error(PermanentProviderError("carrier rejected", provider_error_code="30007"))
    message = build_message()
    _persist(session_factory, message)

    _dispatcher(session_factory, provider, clock=_later_clock()).execute(
        message.id, has_retries_left=True
    )

    assert [e for e in _consent_events(session_factory) if e.kind == ConsentKind.REVOKED] == []
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        assert uow.consents.current_status(message.to) is ConsentStatus.GRANTED
