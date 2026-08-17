"""Process one delivery report (DLR), already normalized by the provider's parser.

Reports arrive duplicated and out of order: the message state machine decides what applies;
every event is persisted with the ``applied`` flag either way. A report may also arrive before
the dispatch transaction that persists the SID commits — that case is reported as
NOT_FOUND_RETRY so the caller re-schedules briefly instead of dropping the report.

Provider wire formats never reach this layer: the Twilio form and the AWS event JSON are both
turned into ``ProviderStatusReport`` by the respective adapter.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum

import structlog

from sms.domain.model.provider_events import ProviderStatusEvent, ProviderStatusReport
from sms.domain.ports.clock import Clock
from sms.domain.ports.uow import UnitOfWork

_logger = structlog.get_logger(__name__)


class ProcessStatusOutcome(StrEnum):
    APPLIED = "applied"
    IGNORED = "ignored"
    NOT_FOUND_RETRY = "not_found_retry"
    UNMATCHED_RECORDED = "unmatched_recorded"
    # Returned by the callers (webhook task / SQS consumer) when the payload could not be
    # parsed into a report at all.
    INVALID = "invalid"


class ProcessStatusEvent:
    def __init__(self, uow: UnitOfWork, clock: Clock) -> None:
        self._uow = uow
        self._clock = clock

    def execute(
        self,
        report: ProviderStatusReport,
        received_at: datetime,
        *,
        allow_retry: bool,
    ) -> ProcessStatusOutcome:
        sid = report.provider_sid

        with self._uow as uow:
            message = uow.messages.get_by_provider_sid(sid)
            if message is None:
                if allow_retry:
                    # Likely a race with the dispatch commit that persists the SID.
                    _logger.info("status_event_message_not_yet_visible", provider_sid=sid)
                    return ProcessStatusOutcome.NOT_FOUND_RETRY
                uow.provider_events.add(self._event(report, received_at, False))
                uow.commit()
                _logger.error("status_event_unmatched", provider_sid=sid)
                return ProcessStatusOutcome.UNMATCHED_RECORDED

            applied = False
            if report.target_status is None:
                _logger.info(
                    "status_event_not_terminal",
                    provider_sid=sid,
                    provider_status=report.raw_status,
                )
            else:
                result = message.apply_provider_status(
                    report.target_status,
                    self._clock.now(),
                    provider_error_code=report.error_code,
                )
                applied = result.applied
                if applied:
                    uow.messages.save(message)
                else:
                    # Duplicate or retroactive: expected with at-least-once delivery —
                    # record, don't apply.
                    _logger.warning(
                        "status_event_ignored",
                        provider_sid=sid,
                        reason=result.reason,
                        from_status=result.from_status.value,
                        to_status=result.to_status.value,
                    )
            uow.provider_events.add(self._event(report, received_at, applied))
            uow.commit()

        if applied:
            _logger.info(
                "status_event_applied", provider_sid=sid, provider_status=report.raw_status
            )
            return ProcessStatusOutcome.APPLIED
        return ProcessStatusOutcome.IGNORED

    @staticmethod
    def _event(
        report: ProviderStatusReport,
        received_at: datetime,
        applied: bool,
    ) -> ProviderStatusEvent:
        return ProviderStatusEvent(
            id=uuid.uuid4(),
            provider=report.provider,
            provider_message_sid=report.provider_sid,
            status=report.raw_status,
            error_code=report.error_code,
            payload=report.payload,
            received_at=received_at,
            applied=applied,
        )
