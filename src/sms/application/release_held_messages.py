"""Release held messages whose quiet-hours window has opened (runs on the beat schedule)."""

from __future__ import annotations

import structlog

from sms.domain.ports.clock import Clock
from sms.domain.ports.queue import SendQueue
from sms.domain.ports.uow import UnitOfWork

_logger = structlog.get_logger(__name__)

# Upper bound per run; the beat fires every minute, so a burst larger than this just takes a
# few extra runs instead of one unbounded transaction.
RELEASE_BATCH_SIZE = 100


class ReleaseHeldMessages:
    def __init__(self, uow: UnitOfWork, clock: Clock, queue: SendQueue) -> None:
        self._uow = uow
        self._clock = clock
        self._queue = queue

    def execute(self) -> int:
        now = self._clock.now()
        with self._uow as uow:
            due = uow.messages.list_held_due(now=now, limit=RELEASE_BATCH_SIZE)
            for message in due:
                message.release(now)
                uow.messages.save(message)
            uow.commit()

        for message in due:
            self._queue.enqueue_dispatch(message.id)

        if due:
            _logger.info("held_messages_released", count=len(due))
        return len(due)
