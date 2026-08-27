"""Deliver one queued message through the provider (runs in the worker).

Transaction choreography (crash guard, D-006):
1. First transaction: queued → sending, committed *before* the provider call.
2. Provider call happens outside any transaction.
3. Second transaction: sending → sent (SID persisted in the same commit), or the error path.

A task that finds the message already in 'sending' does NOT resend — a previous dispatch may
have crashed after the provider accepted the message. Transient errors requeue the message
(sending → queued) and report RETRY_SCHEDULED so the worker task schedules the retry.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

import structlog

from sms.application.revoke_consent import RevokeConsent
from sms.domain.errors import PermanentProviderError, TransientProviderError
from sms.domain.model.consent import ConsentChannel, ConsentStatus
from sms.domain.model.ids import MessageId
from sms.domain.model.message import Message, MessagePurpose, MessageStatus
from sms.domain.ports.clock import Clock
from sms.domain.ports.provider import SmsProvider
from sms.domain.ports.rate_limiter import RateLimiter
from sms.domain.ports.uow import UnitOfWork

_logger = structlog.get_logger(__name__)

RETRIES_EXHAUSTED_ERROR_CODE = "retries_exhausted"

# Requester recorded on keyword auto-replies (HELP/START). These are compliance responses to
# a user-initiated inbound message, so they are exempt from the consent gate below — a HELP
# can come from a number that never registered consent (D-018).
AUTO_REPLY_REQUESTER = "system:auto-reply"


def _consent_allows_dispatch(purpose: MessagePurpose, status: ConsentStatus) -> bool:
    """Whether a message may still go out, given what the trail says now.

    This is the *second* consent check, and it has to answer exactly as the first one did or the
    exemption is theatre: the route would answer 202 and the worker would cancel the message
    seconds later, leaving the caller with a success it never got. That failure is silent by
    construction, which is why the rule lives in one function both sides of the story can be
    read against.

    A verification is exempt from `NONE` only. `REVOKED` stops everything: STOP is absolute for
    the carrier, and the provider refuses the send anyway (D-025 — a permanent opt-out error
    from the provider records the revocation in the trail). "Never consented" and "asked to
    stop" look adjacent in an enum and are opposite in law.
    """
    if status is ConsentStatus.GRANTED:
        return True
    if status is ConsentStatus.REVOKED:
        return False
    return purpose is MessagePurpose.VERIFICATION


class DispatchOutcome(StrEnum):
    SENT = "sent"
    NOT_FOUND = "not_found"
    SKIPPED = "skipped"
    CANCELED_NO_CONSENT = "canceled_no_consent"
    RATE_LIMITED = "rate_limited"
    FAILED_PERMANENT = "failed_permanent"
    RETRY_SCHEDULED = "retry_scheduled"
    FAILED_RETRIES_EXHAUSTED = "failed_retries_exhausted"


@dataclass(frozen=True, slots=True)
class DispatchResult:
    outcome: DispatchOutcome
    provider_sid: str | None = None
    provider_error_code: str | None = None
    # Set when rate limited: how long the task should wait before re-enqueueing.
    retry_after_seconds: float | None = None


class DispatchMessage:
    def __init__(
        self,
        uow: UnitOfWork,
        clock: Clock,
        provider: SmsProvider,
        rate_limiter: RateLimiter,
        revoke_consent: RevokeConsent,
        provider_name: str,
    ) -> None:
        self._uow = uow
        self._clock = clock
        self._provider = provider
        self._rate_limiter = rate_limiter
        # Holds its own unit of work (the composition root hands out a fresh one per use
        # case), so calling it never nests a transaction inside this one.
        self._revoke_consent = revoke_consent
        self._provider_name = provider_name

    def execute(self, message_id: MessageId, *, has_retries_left: bool) -> DispatchResult:
        with self._uow as uow:
            message = uow.messages.get(message_id)
            if message is None:
                _logger.error("dispatch_message_not_found", message_id=str(message_id))
                return DispatchResult(DispatchOutcome.NOT_FOUND)
            if message.status is not MessageStatus.QUEUED:
                # 'sending' = crash guard (never resend); terminal = duplicate task delivery;
                # 'held' = not due yet. All are safe no-ops for an at-least-once queue.
                _logger.warning(
                    "dispatch_skipped",
                    message_id=str(message_id),
                    status=message.status.value,
                )
                return DispatchResult(DispatchOutcome.SKIPPED)
            if message.body is None:
                # Unreachable in the normal flow (bodies are only purged after 30 days);
                # guards against dispatching a purged message instead of crashing.
                _logger.error("dispatch_body_purged", message_id=str(message_id))
                return DispatchResult(DispatchOutcome.SKIPPED)
            # Consent re-check: a STOP or API revocation may have landed while the message
            # sat queued or held (D-002/D-003). Never send past a revocation. Keyword
            # auto-replies are exempt (see AUTO_REPLY_REQUESTER).
            if message.requester != AUTO_REPLY_REQUESTER and not _consent_allows_dispatch(
                message.purpose, uow.consents.current_status(message.to)
            ):
                message.cancel(self._clock.now())
                uow.messages.save(message)
                uow.commit()
                _logger.warning(
                    "dispatch_canceled_no_consent",
                    message_id=str(message_id),
                    to=message.to.value,  # masked by the logging processor
                )
                return DispatchResult(DispatchOutcome.CANCELED_NO_CONSENT)
            # 10DLC MPS budget, per sender number, checked before any state change so a
            # rate-limited message simply stays queued (D-015).
            acquire = self._rate_limiter.try_acquire(message.from_number)
            if not acquire.allowed:
                _logger.info(
                    "dispatch_rate_limited",
                    message_id=str(message_id),
                    retry_after_seconds=acquire.retry_after_seconds,
                )
                return DispatchResult(
                    DispatchOutcome.RATE_LIMITED,
                    retry_after_seconds=acquire.retry_after_seconds,
                )
            body = message.body
            message.mark_sending(self._clock.now())
            uow.messages.save(message)
            uow.commit()

        try:
            sent = self._provider.send(to=message.to, from_number=message.from_number, body=body)
        except PermanentProviderError as exc:
            self._mark_failed(message_id, exc.provider_error_code)
            _logger.warning(
                "dispatch_failed_permanent",
                message_id=str(message_id),
                provider_error_code=exc.provider_error_code,
            )
            if exc.recipient_opted_out and message.requester != AUTO_REPLY_REQUESTER:
                self._revoke_after_provider_block(message)
            elif exc.recipient_opted_out:
                # A blocked auto-reply says nothing about the user's intent, and acting on it
                # would be actively wrong: the START confirmation is enqueued right after
                # ProcessInboundMessage records a fresh GRANTED, while the provider's own
                # opt-out list may still hold the number (AWS only allows one
                # DeleteOptedOutNumber per 30 days). Revoking here would silently reverse an
                # explicit opt-in and cancel everything pending for that number.
                _logger.warning(
                    "dispatch_auto_reply_blocked_by_opt_out",
                    message_id=str(message_id),
                    to=message.to.value,  # masked by the logging processor
                    provider=self._provider_name,
                )
            return DispatchResult(
                DispatchOutcome.FAILED_PERMANENT, provider_error_code=exc.provider_error_code
            )
        except TransientProviderError:
            if has_retries_left:
                self._requeue(message_id)
                _logger.info("dispatch_retry_scheduled", message_id=str(message_id))
                return DispatchResult(DispatchOutcome.RETRY_SCHEDULED)
            self._mark_failed(message_id, RETRIES_EXHAUSTED_ERROR_CODE)
            _logger.error("dispatch_retries_exhausted", message_id=str(message_id))
            return DispatchResult(
                DispatchOutcome.FAILED_RETRIES_EXHAUSTED,
                provider_error_code=RETRIES_EXHAUSTED_ERROR_CODE,
            )

        with self._uow as uow:
            persisted = self._require_sending(uow, message_id)
            persisted.mark_sent(sent.provider_sid, self._clock.now())
            uow.messages.save(persisted)
            uow.commit()
        _logger.info("dispatch_sent", message_id=str(message_id), provider_sid=sent.provider_sid)
        return DispatchResult(DispatchOutcome.SENT, provider_sid=sent.provider_sid)

    def _revoke_after_provider_block(self, message: Message) -> None:
        """Record the revocation the provider just told us about (D-025).

        The provider refused the send because the destination is opted out on its side — a
        STOP that never reached our inbound consumer (AWS toll-free does not document whether
        it forwards STOP; international sends have no inbound path at all). Without this, the
        consent gate keeps approving sends and the trail keeps claiming consent is active.

        Runs *after* the failure is committed, in its own transaction. The window between the
        two commits is harmless: it can only make the consent gate more restrictive. The
        message is already correctly failed by this point, so a revocation that blows up must
        not take the dispatch result down with it — it is logged for reconciliation instead.
        """
        try:
            canceled = self._revoke_consent.execute(
                phone=message.to.value,
                actor=f"provider:{self._provider_name}",
                channel=ConsentChannel.PROVIDER_BLOCK,
                skip_if_already_revoked=True,
            )
        except Exception:
            _logger.exception(
                "dispatch_revocation_after_provider_block_failed",
                message_id=str(message.id),
                to=message.to.value,  # masked by the logging processor
                provider=self._provider_name,
            )
            return
        _logger.warning(
            "dispatch_revoked_after_provider_block",
            message_id=str(message.id),
            to=message.to.value,  # masked by the logging processor
            provider=self._provider_name,
            canceled_messages=canceled,
        )

    def _mark_failed(self, message_id: MessageId, error_code: str) -> None:
        with self._uow as uow:
            message = self._require_sending(uow, message_id)
            message.mark_failed(error_code, self._clock.now())
            uow.messages.save(message)
            uow.commit()

    def _requeue(self, message_id: MessageId) -> None:
        with self._uow as uow:
            message = self._require_sending(uow, message_id)
            message.requeue_for_retry(self._clock.now())
            uow.messages.save(message)
            uow.commit()

    @staticmethod
    def _require_sending(uow: UnitOfWork, message_id: MessageId) -> Message:
        message = uow.messages.get(message_id)
        if message is None:
            raise LookupError(f"Message {message_id} vanished mid-dispatch")
        return message
