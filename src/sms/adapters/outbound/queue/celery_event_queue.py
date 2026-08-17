"""EventQueue implementation: publishes webhook payloads to the Celery 'events' queue."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from celery import Celery

STATUS_EVENT_TASK_NAME = "sms.events.process_status_event"
INBOUND_TASK_NAME = "sms.events.process_inbound_message"
EVENTS_QUEUE_NAME = "events"


class CeleryEventQueue:
    def __init__(self, celery_app: Celery) -> None:
        self._celery = celery_app

    def enqueue_status_event(self, params: Mapping[str, str], received_at: datetime) -> None:
        self._celery.send_task(
            STATUS_EVENT_TASK_NAME,
            args=[dict(params), received_at.isoformat()],
            queue=EVENTS_QUEUE_NAME,
        )

    def enqueue_inbound(self, params: Mapping[str, str], received_at: datetime) -> None:
        self._celery.send_task(
            INBOUND_TASK_NAME,
            args=[dict(params), received_at.isoformat()],
            queue=EVENTS_QUEUE_NAME,
        )
