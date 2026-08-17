"""Queue ports. Enqueueing happens *after* the transaction commits — a message that fails to
enqueue stays 'queued' in the database and is picked up by the sweeper (see docs/design.md)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Protocol

from sms.domain.model.ids import MessageId


class SendQueue(Protocol):
    def enqueue_dispatch(self, message_id: MessageId) -> None:
        """Schedule the dispatch of an accepted message."""
        ...


class EventQueue(Protocol):
    def enqueue_status_event(self, params: Mapping[str, str], received_at: datetime) -> None:
        """Queue a raw delivery-report callback for asynchronous processing — the webhook
        endpoint must answer 2xx fast and never process inline."""
        ...

    def enqueue_inbound(self, params: Mapping[str, str], received_at: datetime) -> None:
        """Queue a raw inbound-message callback (keyword processing)."""
        ...
