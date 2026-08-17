"""Maintenance sweep (beat, every 5 minutes) for the two known crash windows:

- 'sending' stuck past the threshold: a dispatch crashed around the provider call. Never
  resent (D-006) — marked failed with error_code=reconciliation_required for manual follow-up
  against the provider's logs.
- 'queued' untouched past the threshold: the process died between commit and enqueue, or the
  broker lost the task. Safe to re-enqueue: dispatch skips anything no longer queued.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

import structlog

from sms.domain.ports.clock import Clock
from sms.domain.ports.queue import SendQueue
from sms.domain.ports.uow import UnitOfWork

_logger = structlog.get_logger(__name__)

RECONCILIATION_ERROR_CODE = "reconciliation_required"
SWEEP_BATCH_SIZE = 100


@dataclass(frozen=True, slots=True)
class SweepConfig:
    stuck_sending_after_seconds: int
    requeue_queued_after_seconds: int


@dataclass(frozen=True, slots=True)
class SweepResult:
    failed_for_reconciliation: int
    requeued: int


class SweepStuckMessages:
    def __init__(
        self, uow: UnitOfWork, clock: Clock, queue: SendQueue, config: SweepConfig
    ) -> None:
        self._uow = uow
        self._clock = clock
        self._queue = queue
        self._config = config

    def execute(self) -> SweepResult:
        now = self._clock.now()
        with self._uow as uow:
            stuck = uow.messages.list_stuck_sending(
                older_than=now - timedelta(seconds=self._config.stuck_sending_after_seconds),
                limit=SWEEP_BATCH_SIZE,
            )
            for message in stuck:
                message.mark_failed(RECONCILIATION_ERROR_CODE, now)
                uow.messages.save(message)
                _logger.error(
                    "message_requires_reconciliation",
                    message_id=str(message.id),
                    provider_sid=message.provider_sid,
                )

            stale = uow.messages.list_queued_stale(
                older_than=now - timedelta(seconds=self._config.requeue_queued_after_seconds),
                limit=SWEEP_BATCH_SIZE,
            )
            for message in stale:
                message.touch(now)  # so the next sweep does not re-enqueue it again
                uow.messages.save(message)
            uow.commit()

        for message in stale:
            self._queue.enqueue_dispatch(message.id)

        # Unconditional, including a sweep that found nothing: this line is the beat's
        # heartbeat. The operational alarm for a dead beat is defined as the *absence* of it
        # (deploy-checklist section 6), and while it only fired when there was something to
        # report, an idle-but-healthy gateway was indistinguishable from a beat that had died —
        # the alarm would have fired on a healthy system until whoever was on call ignored it.
        _logger.info("sweep_completed", failed_for_reconciliation=len(stuck), requeued=len(stale))
        return SweepResult(failed_for_reconciliation=len(stuck), requeued=len(stale))
