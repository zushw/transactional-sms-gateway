"""Celery application factory. Two queues per the design: ``send`` (dispatch) and ``events``
(webhook processing).

Only the factory lives here so importing this module never touches the environment; the CLI
entrypoint with the module-level instance is ``sms.adapters.inbound.worker.main``. Celery
handles SIGTERM with a warm shutdown (finishes in-flight tasks) — graceful by default.
"""

from __future__ import annotations

from celery import Celery
from celery.schedules import crontab

from sms.config.logging import configure_logging
from sms.config.metrics import metrics_config
from sms.config.settings import Settings


def create_celery_app(settings: Settings) -> Celery:
    configure_logging(settings.log_level, metrics=metrics_config(settings))
    celery = Celery("sms", broker=settings.redis_url)
    celery.conf.update(
        task_serializer="json",
        accept_content=["json"],
        result_backend=None,
        timezone="UTC",
        enable_utc=True,
        # A task lost mid-flight must be redelivered; every task is idempotent by design
        # (see docs/decisions.md D-006).
        task_acks_late=True,
        broker_connection_retry_on_startup=True,
        task_default_queue="send",
        task_routes={"sms.events.*": {"queue": "events"}},
        # Worker-side import of the task modules (producers reference tasks by name only).
        imports=("sms.adapters.inbound.worker.tasks",),
        beat_schedule={
            "release-held-messages": {
                "task": "sms.send.release_held_messages",
                "schedule": 60.0,
            },
            "sweep-stuck-messages": {
                "task": "sms.maintenance.sweep_stuck_messages",
                "schedule": 300.0,
            },
            "purge-message-bodies": {
                "task": "sms.maintenance.purge_message_bodies",
                # Daily, off-peak UTC (retention is day-granular; the exact hour is irrelevant).
                "schedule": crontab(hour="4", minute="0"),
            },
        },
    )
    return celery
