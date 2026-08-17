"""SQS consumer mechanics: envelope handling, delete-after-commit, and the DLR race.

The race is the subtle one. A delivery report can beat the dispatch commit that persists the
SID; that is normal, not a poison pill, so it must be retried without ever counting toward the
redrive policy that would send it to the DLQ.
"""

import json
from datetime import UTC, datetime
from typing import Any

from sms.adapters.inbound.aws_events.consumer import SqsConsumerConfig, SqsEventConsumer
from sms.application.process_inbound_message import ProcessInboundOutcome
from sms.application.process_status_event import ProcessStatusOutcome
from tests.unit.test_aws_events import DLR_EVENT, INBOUND_EVENT

DLR_QUEUE = "https://sqs.us-east-1.amazonaws.com/1/dlr"
INBOUND_QUEUE = "https://sqs.us-east-1.amazonaws.com/1/inbound"
NOW = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)


class FakeSqs:
    """Serves each queue's messages once, then returns empty like a real long poll would."""

    def __init__(self, by_queue: dict[str, list[dict[str, Any]]]) -> None:
        self._by_queue = {url: list(messages) for url, messages in by_queue.items()}
        self.deleted: list[str] = []
        self.visibility_changes: list[tuple[str, int]] = []

    def receive_message(self, **kwargs: Any) -> dict[str, Any]:
        pending = self._by_queue.get(kwargs["QueueUrl"], [])
        self._by_queue[kwargs["QueueUrl"]] = []
        return {"Messages": pending} if pending else {}

    def delete_message(self, **kwargs: Any) -> None:
        self.deleted.append(kwargs["ReceiptHandle"])

    def change_message_visibility(self, **kwargs: Any) -> None:
        self.visibility_changes.append((kwargs["ReceiptHandle"], kwargs["VisibilityTimeout"]))


class RecordingUseCase:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[Any] = []

    def execute(self, report: Any, received_at: datetime, **kwargs: Any) -> Any:
        self.calls.append((report, received_at, kwargs))
        return self._outcomes.pop(0) if self._outcomes else self._outcomes


class FakeClock:
    def now(self) -> datetime:
        return NOW


class FakeComponents:
    def __init__(self, status_use_case: Any = None, inbound_use_case: Any = None) -> None:
        self.clock = FakeClock()
        self._status = status_use_case
        self._inbound = inbound_use_case

    def process_status_event_use_case(self) -> Any:
        return self._status

    def process_inbound_message_use_case(self) -> Any:
        return self._inbound


def _sqs_message(body: dict[str, Any], *, handle: str, receive_count: int = 1) -> dict[str, Any]:
    return {
        "ReceiptHandle": handle,
        "Body": json.dumps(body),
        "Attributes": {"ApproximateReceiveCount": str(receive_count)},
    }


def _sns_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "Type": "Notification",
        "MessageId": "sns-envelope-id",
        "TopicArn": "arn:aws:sns:us-east-1:1:sms-inbound",
        "Message": json.dumps(payload),
        "Timestamp": "2026-08-15T12:34:56.789Z",
    }


def _consumer(sqs: FakeSqs, components: Any) -> SqsEventConsumer:
    return SqsEventConsumer(
        components=components,
        sqs_client=sqs,
        config=SqsConsumerConfig(
            dlr_queue_url=DLR_QUEUE,
            inbound_queue_url=INBOUND_QUEUE,
            wait_time_seconds=0,
        ),
    )


def test_raw_delivery_report_is_processed_and_deleted() -> None:
    sqs = FakeSqs({DLR_QUEUE: [_sqs_message(DLR_EVENT, handle="h1")]})
    use_case = RecordingUseCase([ProcessStatusOutcome.IGNORED])
    _consumer(sqs, FakeComponents(status_use_case=use_case)).poll_once()

    assert sqs.deleted == ["h1"]
    report, received_at, _ = use_case.calls[0]
    assert report.provider_sid == DLR_EVENT["messageId"]
    # eventTimestamp is epoch milliseconds, not seconds.
    assert received_at == datetime.fromtimestamp(1686975103.470, tz=UTC)


def test_sns_envelope_is_unwrapped_for_inbound() -> None:
    sqs = FakeSqs({INBOUND_QUEUE: [_sqs_message(_sns_envelope(INBOUND_EVENT), handle="h2")]})
    use_case = RecordingUseCase([ProcessInboundOutcome.OPTED_OUT])
    _consumer(sqs, FakeComponents(inbound_use_case=use_case)).poll_once()

    assert sqs.deleted == ["h2"]
    report, received_at, _ = use_case.calls[0]
    assert report.body == "STOP"
    # The inbound payload carries no timestamp of its own: the envelope's is the only signal.
    assert received_at == datetime(2026, 8, 15, 12, 34, 56, 789000, tzinfo=UTC)


def test_report_that_lost_the_race_is_retried_not_deleted() -> None:
    sqs = FakeSqs({DLR_QUEUE: [_sqs_message(DLR_EVENT, handle="h3", receive_count=1)]})
    use_case = RecordingUseCase([ProcessStatusOutcome.NOT_FOUND_RETRY])
    _consumer(sqs, FakeComponents(status_use_case=use_case)).poll_once()

    assert sqs.deleted == []
    assert sqs.visibility_changes == [("h3", 2)]
    assert use_case.calls[0][2] == {"allow_retry": True}


def test_race_budget_is_exhausted_before_the_dlq_would_take_it() -> None:
    # Past max_lookup_receives the report is recorded as unmatched and deleted, so a normal
    # race never reaches maxReceiveCount and never lands in the DLQ.
    sqs = FakeSqs({DLR_QUEUE: [_sqs_message(DLR_EVENT, handle="h4", receive_count=6)]})
    use_case = RecordingUseCase([ProcessStatusOutcome.UNMATCHED_RECORDED])
    _consumer(sqs, FakeComponents(status_use_case=use_case)).poll_once()

    assert use_case.calls[0][2] == {"allow_retry": False}
    assert sqs.deleted == ["h4"]


def test_failure_leaves_the_message_on_the_queue() -> None:
    class Exploding:
        def execute(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("database is down")

    sqs = FakeSqs({DLR_QUEUE: [_sqs_message(DLR_EVENT, handle="h5")]})
    _consumer(sqs, FakeComponents(status_use_case=Exploding())).poll_once()

    # Never deleted: it reappears after the visibility timeout instead of being lost.
    assert sqs.deleted == []


def test_undecodable_body_is_left_for_the_dlq() -> None:
    sqs = FakeSqs({DLR_QUEUE: [{"ReceiptHandle": "h6", "Body": "not json", "Attributes": {}}]})
    _consumer(sqs, FakeComponents()).poll_once()

    assert sqs.deleted == []


def test_event_without_message_id_is_dropped_instead_of_looping() -> None:
    # Nothing can be recorded without a SID, so retrying forever would just burn the queue.
    sqs = FakeSqs({DLR_QUEUE: [_sqs_message({"messageStatus": "DELIVERED"}, handle="h7")]})
    _consumer(sqs, FakeComponents()).poll_once()

    assert sqs.deleted == ["h7"]
