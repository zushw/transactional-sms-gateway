"""Entrypoint of the AWS events consumer: ``python -m sms.adapters.inbound.aws_events``.

Shutdown is graceful by design: SIGTERM/SIGINT only stop the *next* poll, so messages already
being handled finish and get deleted. Anything still in flight when the process dies simply
becomes visible again after the visibility timeout — redelivery, not loss.
"""

from __future__ import annotations

import signal
import sys
from types import FrameType

import boto3
import structlog
from botocore.config import Config

from sms.adapters.inbound.aws_events.consumer import SqsConsumerConfig, SqsEventConsumer
from sms.config.composition import build_components
from sms.config.logging import configure_logging
from sms.config.metrics import metrics_config
from sms.config.settings import Settings, load_settings

_logger = structlog.get_logger(__name__)

# The botocore read timeout must exceed the long-poll wait, otherwise every empty poll ends in
# a ReadTimeoutError instead of an empty response.
_READ_TIMEOUT_MARGIN_SECONDS = 10


class _ShutdownFlag:
    def __init__(self) -> None:
        self.requested = False

    def request(self, signum: int, frame: FrameType | None) -> None:
        _logger.info("aws_events_shutdown_requested", signal=signum)
        self.requested = True


def _build_config(settings: Settings) -> SqsConsumerConfig:
    if not settings.aws_dlr_queue_url or not settings.aws_inbound_queue_url:
        raise SystemExit(
            "The AWS events consumer needs SMS_AWS_DLR_QUEUE_URL and SMS_AWS_INBOUND_QUEUE_URL"
        )
    return SqsConsumerConfig(
        dlr_queue_url=settings.aws_dlr_queue_url,
        inbound_queue_url=settings.aws_inbound_queue_url,
        wait_time_seconds=settings.aws_sqs_wait_time_seconds,
    )


def main() -> int:
    settings = load_settings()
    configure_logging(settings.log_level, metrics=metrics_config(settings))
    config = _build_config(settings)

    if not settings.aws_region:
        raise SystemExit("The AWS events consumer needs SMS_AWS_REGION")

    components = build_components(settings)
    sqs = boto3.client(
        "sqs",
        region_name=settings.aws_region,
        config=Config(
            read_timeout=config.wait_time_seconds + _READ_TIMEOUT_MARGIN_SECONDS,
            retries={"mode": "standard"},
        ),
    )
    consumer = SqsEventConsumer(components=components, sqs_client=sqs, config=config)

    shutdown = _ShutdownFlag()
    signal.signal(signal.SIGTERM, shutdown.request)
    signal.signal(signal.SIGINT, shutdown.request)

    _logger.info(
        "aws_events_consumer_started",
        dlr_queue_url=config.dlr_queue_url,
        inbound_queue_url=config.inbound_queue_url,
    )
    try:
        while not shutdown.requested:
            consumer.poll_once()
    finally:
        components.close()
        _logger.info("aws_events_consumer_stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
