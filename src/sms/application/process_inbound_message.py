"""Process one inbound SMS, already normalized by the provider's parser: dedup, keyword
handling, auto-replies.

Keyword semantics (CTIA families, exact match after trim — see domain.model.inbound):
- STOP family: appends a ``revoked`` consent event (immediate effect) and cancels every
  pending (held/queued) message to that number, all in one transaction. No auto-reply from
  us: the provider's own opt-out handling sends the mandated confirmation and blocks the
  number carrier-side — true both for Twilio (D-018) and for AWS toll-free, where STOP/UNSTOP
  are handled at carrier level.

  **That holds only for the carrier-recognised words.** The Portuguese additions (D-026) are
  ours alone: no carrier matches them, so the user gets no confirmation and no carrier-side
  block, and our trail is stricter than the provider's. Deliberate — honouring a clear opt-out
  beats ignoring it — but it means a revocation with no acknowledgement to the user. If
  auto-replies are ever enabled for Brazilian traffic, this branch is where a STOP
  confirmation would have to be added.
- START family: appends a fresh ``granted`` consent event (the inbound text is the audit
  consent_text). Optional auto-reply.
- HELP family: optional auto-reply. No consent change.
- Anything else: stored for audit, nothing happens (no routing to humans — out of scope).

Auto-replies (disabled by default, D-018) are real messages in the normal pipeline —
persisted, rate limited, dispatched by the worker — created with requester
``system:auto-reply`` (exempt from the consent gate), ``urgent=True`` (a compliance response
must not wait for the quiet-hours window) and idempotency key ``auto-reply:<inbound sid>``,
so a duplicated delivery can never produce two replies.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

import structlog

from sms.application.dispatch_message import AUTO_REPLY_REQUESTER
from sms.domain.model.body import MessageBody
from sms.domain.model.consent import ConsentChannel, ConsentEvent, ConsentKind
from sms.domain.model.ids import IdempotencyKey, MessageId
from sms.domain.model.inbound import InboundMessage, Keyword, match_keyword
from sms.domain.model.message import Message
from sms.domain.model.phone import US_COUNTRY_CODE, PhoneNumber
from sms.domain.model.provider_events import ProviderInboundReport
from sms.domain.ports.clock import Clock
from sms.domain.ports.queue import SendQueue
from sms.domain.ports.uow import UnitOfWork

_logger = structlog.get_logger(__name__)

# Bound on pending messages canceled per STOP (same rationale as RevokeConsent).
CANCEL_BATCH_SIZE = 1000


@dataclass(frozen=True, slots=True)
class InboundConfig:
    auto_replies_enabled: bool
    help_reply_text: str
    start_reply_text: str
    price_per_segment_usd: Decimal
    # Same destination scope SendMessage enforces. An auto-reply is a real outbound message
    # that skips that use case entirely, so without this a HELP from an unserved country
    # would produce a send outside the configured scope (D-026). Country keys are E.164
    # calling codes.
    allowed_country_codes: frozenset[int] = frozenset({US_COUNTRY_CODE})
    price_per_segment_usd_by_country: Mapping[int, Decimal] = field(default_factory=dict)

    def price_for(self, number: PhoneNumber) -> Decimal:
        return self.price_per_segment_usd_by_country.get(
            number.country_code, self.price_per_segment_usd
        )


class ProcessInboundOutcome(StrEnum):
    OPTED_OUT = "opted_out"
    OPTED_IN = "opted_in"
    HELP_HANDLED = "help_handled"
    STORED = "stored"
    DUPLICATE = "duplicate"
    INVALID = "invalid"


class ProcessInboundMessage:
    def __init__(
        self, uow: UnitOfWork, clock: Clock, queue: SendQueue, config: InboundConfig
    ) -> None:
        self._uow = uow
        self._clock = clock
        self._queue = queue
        self._config = config

    def execute(
        self, report: ProviderInboundReport, received_at: datetime
    ) -> ProcessInboundOutcome:
        sid = report.provider_sid
        body = report.body
        from_number = report.from_number
        to_number = report.to_number

        keyword = match_keyword(body)
        now = self._clock.now()
        inbound = InboundMessage(
            id=uuid.uuid4(),
            provider=report.provider,
            provider_sid=sid,
            from_number=from_number,
            to_number=to_number,
            body=body,
            matched_keyword=keyword,
            received_at=received_at,
            processed_at=now,
            body_purged_at=None,
        )

        reply: Message | None = None
        with self._uow as uow:
            if not uow.inbounds.add_if_absent(inbound):
                # Duplicate webhook delivery: everything below already happened once.
                _logger.info("inbound_duplicate", provider_sid=sid)
                return ProcessInboundOutcome.DUPLICATE

            if keyword is Keyword.STOP:
                uow.consents.append(
                    self._consent_event(ConsentKind.REVOKED, from_number, body, sid, now)
                )
                pending = uow.messages.list_pending_for(from_number, limit=CANCEL_BATCH_SIZE)
                for message in pending:
                    message.cancel(now)
                    uow.messages.save(message)
            elif keyword is Keyword.START:
                uow.consents.append(
                    self._consent_event(ConsentKind.GRANTED, from_number, body, sid, now)
                )
                reply = self._build_reply(
                    sid, from_number, to_number, self._config.start_reply_text, now
                )
            elif keyword is Keyword.HELP:
                reply = self._build_reply(
                    sid, from_number, to_number, self._config.help_reply_text, now
                )

            if reply is not None:
                uow.messages.add(reply)
            uow.commit()

        if reply is not None:
            self._queue.enqueue_dispatch(reply.id)

        outcome = self._outcome(keyword)
        _logger.info(
            "inbound_processed",
            provider_sid=sid,
            from_number=from_number.value,  # masked by the logging processor
            keyword=keyword.value if keyword else None,
            outcome=outcome.value,
            reply_enqueued=reply is not None,
        )
        return outcome

    def _build_reply(
        self,
        inbound_sid: str,
        to: PhoneNumber,
        from_number: PhoneNumber,
        text: str,
        now: datetime,
    ) -> Message | None:
        if not self._config.auto_replies_enabled:
            return None
        if to.country_code not in self._config.allowed_country_codes:
            # The inbound itself is still recorded and its keyword still honoured; only the
            # reply is suppressed, because replying means sending outside the served scope.
            _logger.warning(
                "auto_reply_skipped_unsupported_country",
                provider_sid=inbound_sid,
                to=to.value,  # masked by the logging processor
                country_code=to.country_code,
            )
            return None
        fingerprint = hashlib.sha256(f"auto-reply:{inbound_sid}:{text}".encode()).hexdigest()
        return Message.create(
            id=MessageId.new(),
            to=to,
            from_number=from_number,  # reply from the number the user texted
            body=MessageBody(text),
            urgent=True,  # compliance response: never held for quiet hours
            recipient_timezone=None,
            idempotency_key=IdempotencyKey(f"auto-reply:{inbound_sid}"),
            request_fingerprint=fingerprint,
            requester=AUTO_REPLY_REQUESTER,
            price_per_segment_usd=self._config.price_for(to),
            now=now,
        )

    @staticmethod
    def _consent_event(
        kind: ConsentKind,
        phone: PhoneNumber,
        inbound_body: str,
        inbound_sid: str,
        now: datetime,
    ) -> ConsentEvent:
        return ConsentEvent(
            id=uuid.uuid4(),
            phone_number=phone,
            kind=kind,
            channel=ConsentChannel.SMS_KEYWORD,
            # The exact text the user sent is the audit record of the (re)grant/revocation.
            consent_text=inbound_body,
            actor=f"inbound:{inbound_sid}",
            occurred_at=now,
        )

    @staticmethod
    def _outcome(keyword: Keyword | None) -> ProcessInboundOutcome:
        if keyword is Keyword.STOP:
            return ProcessInboundOutcome.OPTED_OUT
        if keyword is Keyword.START:
            return ProcessInboundOutcome.OPTED_IN
        if keyword is Keyword.HELP:
            return ProcessInboundOutcome.HELP_HANDLED
        return ProcessInboundOutcome.STORED
