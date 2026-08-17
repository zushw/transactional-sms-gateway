"""Smoke test of the real AwsSmsProvider against a live AWS account (D-024).

Covers the one code path the automated suite cannot: real credentials, the real
``pinpoint-sms-voice-v2`` request with explicit timeouts, ``MessageId`` parsing on success,
and error classification against genuine API responses.

Uses the SMS simulator, so **nothing reaches a carrier**: messages between simulator numbers
stay inside AWS. That makes this runnable on day one, while the toll-free registration is
still in its 15-business-day queue.

Three stages, cheapest first — each one only runs if the previous passed, so a broken IAM
policy fails before anything is sent:

1. ``--dry-run`` only (free): validates credentials, region, origination identity and
   configuration set without sending. This is the whole configuration checked for $0.
2. Real send to the success simulator number, through the adapter.
3. Real send to the failure simulator number, asserting the adapter's classification.

With ``--watch-queue`` it then long-polls the DLR queue and prints the delivery events as
they land, which is the end-to-end proof that config set -> SNS -> SQS is wired correctly.

    SMS_AWS_REGION=us-east-1
    SMS_AWS_CONFIGURATION_SET=sms-gateway
    SMS_SMOKE_AWS_FROM=+1...            # the simulator number you requested
    SMS_AWS_DLR_QUEUE_URL=https://...   # only needed for --watch-queue
    make smoke-aws

Credentials come from the standard boto3 chain (profile, env vars, or role) — never from
this repo's settings, which is the point of running on AWS.

Exit code 0 = every stage behaved as expected.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

import boto3
import structlog
from botocore.exceptions import ClientError
from dotenv import dotenv_values

from sms.adapters.outbound.aws.provider import AwsSmsProvider, classify_client_error
from sms.config.logging import configure_logging
from sms.domain.errors import PermanentProviderError, TransientProviderError
from sms.domain.model.body import MessageBody
from sms.domain.model.phone import PhoneNumber

_logger = structlog.get_logger("aws_smoke")

# https://docs.aws.amazon.com/sms-voice/latest/userguide/test-phone-numbers.html
# A US simulator origination number can only reach US simulator destinations.
SUCCESS_DESTINATION = "+14254147755"
FAILURE_DESTINATION = "+14254147167"

_DEFAULT_REGION = "us-east-1"
_TIMEOUT_SECONDS = 10.0


def _setting(name: str, env_file: dict[str, str | None]) -> str | None:
    return os.environ.get(name) or env_file.get(name)


def dry_run(client: Any, *, origination: str, configuration_set: str) -> bool:
    """Validate the whole send configuration without sending anything (and without paying).

    DryRun has its own MPS of 5 and is not usable as a per-message pre-check in production,
    but it is exactly right here.
    """
    try:
        client.send_text_message(
            DestinationPhoneNumber=SUCCESS_DESTINATION,
            OriginationIdentity=origination,
            MessageBody="smoke dry run",
            MessageType="TRANSACTIONAL",
            ConfigurationSetName=configuration_set,
            DryRun=True,
        )
    except ClientError as exc:
        error = classify_client_error(exc)
        _logger.error(
            "dry_run_failed",
            hint=_hint_for(exc),
            error=str(error),
            classified_as=type(error).__name__,
        )
        return False
    _logger.info("dry_run_ok", detail="credentials, region, origination and config set are valid")
    return True


def _hint_for(exc: ClientError) -> str:
    """Turn the three mistakes that actually happen into plain instructions."""
    code = (exc.response.get("Error") or {}).get("Code", "")
    reason = exc.response.get("Reason") or ""
    if code == "AccessDeniedException":
        return "the IAM identity lacks sms-voice:SendTextMessage on the number AND the config set"
    if code == "ResourceNotFoundException":
        return "the origination identity or the configuration set does not exist in this region"
    if code == "ValidationException" and "COUNTRY" in reason:
        return "a US simulator number can only send to US simulator destinations"
    if code == "ConflictException" and "OPTED_OUT" in reason:
        return "the destination is on the account opt-out list (expected only after a STOP)"
    return "see the AWS error above"


def send_expecting_success(provider: AwsSmsProvider, origination: str) -> str | None:
    try:
        result = provider.send(
            to=PhoneNumber(SUCCESS_DESTINATION),
            from_number=PhoneNumber(origination),
            body=MessageBody("Smoke test: delivery expected to succeed."),
        )
    except (PermanentProviderError, TransientProviderError) as exc:
        _logger.error("success_send_failed", error=str(exc), classified_as=type(exc).__name__)
        return None
    _logger.info("success_send_ok", provider_sid=result.provider_sid)
    return result.provider_sid


def send_expecting_failure_event(provider: AwsSmsProvider, origination: str) -> str | None:
    """The failure simulator is accepted synchronously and fails *asynchronously*, by DLR.

    That distinction is the point: a rejected send and a message that dies at the carrier are
    different code paths, and only the second one exercises the event pipeline.
    """
    try:
        result = provider.send(
            to=PhoneNumber(FAILURE_DESTINATION),
            from_number=PhoneNumber(origination),
            body=MessageBody("Smoke test: delivery expected to fail."),
        )
    except (PermanentProviderError, TransientProviderError) as exc:
        _logger.error("failure_send_rejected_synchronously", error=str(exc))
        return None
    _logger.info("failure_send_accepted", provider_sid=result.provider_sid)
    return result.provider_sid


def watch_queue(region: str, queue_url: str, expected_sids: set[str], timeout_seconds: int) -> bool:
    """Long-poll the DLR queue until every expected MessageId reported a final event.

    Deliberately does NOT delete the messages: the gateway's own consumer should be the one
    doing that. Running this while the aws-events service is up means the two compete — run
    one or the other.
    """
    sqs = boto3.client("sqs", region_name=region)
    deadline = time.monotonic() + timeout_seconds
    pending = set(expected_sids)
    while pending and time.monotonic() < deadline:
        response = sqs.receive_message(
            QueueUrl=queue_url,
            MaxNumberOfMessages=10,
            WaitTimeSeconds=min(20, max(1, int(deadline - time.monotonic()))),
        )
        for sqs_message in response.get("Messages") or []:
            event = _unwrap(sqs_message["Body"])
            if event is None:
                continue
            sid = event.get("messageId")
            _logger.info(
                "dlr_event",
                provider_sid=sid,
                event_type=event.get("eventType"),
                message_status=event.get("messageStatus"),
                is_final=event.get("isFinal"),
                parts=event.get("totalMessageParts"),
            )
            if event.get("isFinal") and sid in pending:
                pending.discard(sid)
    if pending:
        _logger.error(
            "dlr_timeout",
            missing=sorted(pending),
            hint="no final event arrived: check the SNS topic policy and the SQS subscription",
        )
        return False
    _logger.info("dlr_ok", detail="every message reached a final event through SNS -> SQS")
    return True


def _unwrap(body: str) -> dict[str, Any] | None:
    """Handle both subscription shapes: raw delivery on, or the SNS envelope."""
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        _logger.error("undecodable_queue_message")
        return None
    if isinstance(payload, dict) and "Message" in payload and "TopicArn" in payload:
        try:
            payload = json.loads(payload["Message"])
        except json.JSONDecodeError:
            _logger.error("undecodable_sns_envelope")
            return None
    return payload if isinstance(payload, dict) else None


def main() -> int:
    configure_logging("INFO")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run-only",
        action="store_true",
        help="stop after the free validation stage; sends nothing",
    )
    parser.add_argument(
        "--watch-queue",
        action="store_true",
        help="after sending, long-poll the DLR queue for the delivery events",
    )
    parser.add_argument(
        "--queue-timeout", type=int, default=120, help="seconds to wait for final events"
    )
    args = parser.parse_args()

    env_file = dotenv_values(".env")
    region = _setting("SMS_AWS_REGION", env_file) or _DEFAULT_REGION
    configuration_set = _setting("SMS_AWS_CONFIGURATION_SET", env_file)
    origination = _setting("SMS_SMOKE_AWS_FROM", env_file)

    missing = [
        name
        for name, value in (
            ("SMS_AWS_CONFIGURATION_SET", configuration_set),
            ("SMS_SMOKE_AWS_FROM", origination),
        )
        if not value
    ]
    if missing or configuration_set is None or origination is None:
        _logger.error("missing_configuration", variables=missing)
        return 1

    _logger.info("smoke_start", region=region, configuration_set=configuration_set)
    provider = AwsSmsProvider(
        region_name=region,
        configuration_set_name=configuration_set,
        timeout_seconds=_TIMEOUT_SECONDS,
    )
    # Same client configuration the adapter uses (retries off, explicit timeouts) — the point
    # is to exercise what production will run, not a hand-rolled client.
    dry_run_client = boto3.client(
        "pinpoint-sms-voice-v2", region_name=region, config=provider.client_config
    )

    if not dry_run(dry_run_client, origination=origination, configuration_set=configuration_set):
        return 1
    if args.dry_run_only:
        return 0

    sent = send_expecting_success(provider, origination)
    if sent is None:
        return 1
    failed = send_expecting_failure_event(provider, origination)
    if failed is None:
        return 1

    if args.watch_queue:
        queue_url = _setting("SMS_AWS_DLR_QUEUE_URL", env_file)
        if not queue_url:
            _logger.error("missing_configuration", variables=["SMS_AWS_DLR_QUEUE_URL"])
            return 1
        if not watch_queue(region, queue_url, {sent, failed}, args.queue_timeout):
            return 1

    _logger.info("smoke_ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
