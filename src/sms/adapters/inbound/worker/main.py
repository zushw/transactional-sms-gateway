"""Celery CLI entrypoint: ``celery -A sms.adapters.inbound.worker.main worker|beat``.

Reads settings from the environment at import time — worker/beat processes only.
"""

from __future__ import annotations

from sms.adapters.inbound.worker.celery_app import create_celery_app
from sms.config.settings import load_settings

app = create_celery_app(load_settings())
