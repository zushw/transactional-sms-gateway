"""30-day retention: null out message bodies (outbound and inbound) older than the retention
window. Metadata and status are kept. Runs daily on the beat schedule."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

import structlog

from sms.domain.ports.clock import Clock
from sms.domain.ports.uow import UnitOfWork

_logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class PurgeResult:
    messages_purged: int
    inbound_purged: int


class PurgeMessageBodies:
    def __init__(self, uow: UnitOfWork, clock: Clock, retention_days: int) -> None:
        self._uow = uow
        self._clock = clock
        self._retention_days = retention_days

    def execute(self) -> PurgeResult:
        now = self._clock.now()
        cutoff = now - timedelta(days=self._retention_days)
        with self._uow as uow:
            messages_purged = uow.messages.purge_bodies_older_than(cutoff, purged_at=now)
            inbound_purged = uow.inbounds.purge_bodies_older_than(cutoff, purged_at=now)
            uow.commit()
        _logger.info(
            "message_bodies_purged",
            messages=messages_purged,
            inbound=inbound_purged,
            retention_days=self._retention_days,
        )
        return PurgeResult(messages_purged=messages_purged, inbound_purged=inbound_purged)
