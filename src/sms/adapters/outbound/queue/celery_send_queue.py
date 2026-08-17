"""SendQueue implementation: publishes dispatch tasks to the Celery 'send' queue.

Tasks are referenced by name (no import of the task function) so producers — the API process —
never import worker code.
"""

from __future__ import annotations

from celery import Celery

from sms.domain.model.ids import MessageId

DISPATCH_TASK_NAME = "sms.send.dispatch_message"
SEND_QUEUE_NAME = "send"


class CelerySendQueue:
    def __init__(self, celery_app: Celery) -> None:
        self._celery = celery_app

    def enqueue_dispatch(self, message_id: MessageId) -> None:
        self._celery.send_task(DISPATCH_TASK_NAME, args=[str(message_id)], queue=SEND_QUEUE_NAME)
