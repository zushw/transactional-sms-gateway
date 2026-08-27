"""Persistence ports."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from sms.domain.model.consent import ConsentEvent, ConsentStatus, ConsentTrailEntry
from sms.domain.model.ids import IdempotencyKey, MessageId
from sms.domain.model.inbound import InboundMessage
from sms.domain.model.message import Message
from sms.domain.model.phone import PhoneNumber
from sms.domain.model.provider_events import ProviderStatusEvent


class MessageRepository(Protocol):
    def add(self, message: Message) -> None: ...

    def get(self, message_id: MessageId) -> Message | None: ...

    def get_by_idempotency_key(self, key: IdempotencyKey) -> Message | None: ...

    def get_by_provider_sid(self, provider_sid: str) -> Message | None: ...

    def save(self, message: Message) -> None:
        """Persist mutations of an already-added message."""
        ...

    def list_held_due(self, now: datetime, limit: int) -> list[Message]:
        """Held messages whose quiet-hours window has opened (scheduled_at <= now)."""
        ...

    def list_stuck_sending(self, older_than: datetime, limit: int) -> list[Message]:
        """Messages stuck in 'sending' (crash guard sweep, see D-006)."""
        ...

    def list_queued_stale(self, older_than: datetime, limit: int) -> list[Message]:
        """Queued messages untouched since ``older_than`` — likely orphaned by a crash
        between commit and enqueue; the sweeper re-enqueues them."""
        ...

    def list_pending_for(self, phone: PhoneNumber, limit: int) -> list[Message]:
        """Held or queued messages addressed to ``phone`` (canceled on consent revocation)."""
        ...

    def purge_bodies_older_than(self, cutoff: datetime, purged_at: datetime) -> int:
        """30-day retention: null out bodies of messages created before ``cutoff``.
        Returns the number of purged rows."""
        ...


class ConsentRepository(Protocol):
    def append(self, event: ConsentEvent) -> None:
        """Append-only: there is deliberately no update/delete on the consent trail."""
        ...

    def current_status(self, phone: PhoneNumber) -> ConsentStatus: ...

    def trail(self, phone: PhoneNumber, limit: int) -> list[ConsentTrailEntry]:
        """The number's events, most recent first, capped at ``limit``.

        Same ordering as ``current_status``, which is what lets a caller that asks for both
        derive one from the other instead of running two queries a concurrent write could fall
        between.
        """
        ...


class ProviderEventRepository(Protocol):
    def add(self, event: ProviderStatusEvent) -> None:
        """Append-only record of every received delivery report."""
        ...


class InboundRepository(Protocol):
    def add_if_absent(self, inbound: InboundMessage) -> bool:
        """Insert deduplicated by provider_sid. Returns False when already recorded
        (duplicate webhook delivery)."""
        ...

    def purge_bodies_older_than(self, cutoff: datetime, purged_at: datetime) -> int: ...
