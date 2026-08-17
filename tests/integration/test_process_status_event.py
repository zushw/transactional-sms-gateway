"""ProcessStatusEvent against real Postgres: apply, dedup, out-of-order, non-terminal and
unmatched-SID handling. Every received event must be persisted with its ``applied`` flag.

Reports are built by running Twilio payloads through the real Twilio parser, so these tests
cover the parser/use-case pair rather than a hand-built report."""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from sms.adapters.outbound.persistence.models import ProviderStatusEventRow
from sms.adapters.outbound.persistence.uow import SqlAlchemyUnitOfWork
from sms.adapters.outbound.twilio.events import parse_status_report
from sms.application.process_status_event import (
    ProcessStatusEvent,
    ProcessStatusOutcome,
)
from sms.domain.model.ids import MessageId
from sms.domain.model.message import Message, MessageStatus
from sms.domain.model.provider_events import ProviderStatusReport
from tests.unit.helpers import NOW, FixedClock, build_message

RECEIVED_AT = NOW + timedelta(minutes=1)
SID = "SMdlr0001"


def _sent_message(session_factory: sessionmaker[Session], sid: str = SID) -> Message:
    message = build_message(idempotency_key=f"dlr-{sid}")
    message.mark_sending(NOW)
    message.mark_sent(sid, NOW)
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        uow.messages.add(message)
        uow.commit()
    return message


def _use_case(session_factory: sessionmaker[Session]) -> ProcessStatusEvent:
    return ProcessStatusEvent(
        uow=SqlAlchemyUnitOfWork(session_factory), clock=FixedClock(RECEIVED_AT)
    )


def _events(session_factory: sessionmaker[Session], sid: str = SID) -> list[ProviderStatusEventRow]:
    with session_factory() as session:
        rows = session.scalars(
            select(ProviderStatusEventRow)
            .where(ProviderStatusEventRow.provider_message_sid == sid)
            .order_by(ProviderStatusEventRow.received_at)
        )
        return list(rows)


def _status(session_factory: sessionmaker[Session], message_id: MessageId) -> MessageStatus:
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        message = uow.messages.get(message_id)
        assert message is not None
        return message.status


def _params(status: str, error_code: str | None = None) -> dict[str, str]:
    params = {"MessageSid": SID, "MessageStatus": status}
    if error_code is not None:
        params["ErrorCode"] = error_code
    return params


def _report(status: str, error_code: str | None = None) -> ProviderStatusReport:
    return _parse(_params(status, error_code))


def _parse(params: dict[str, str]) -> ProviderStatusReport:
    report = parse_status_report(params)
    assert report is not None
    return report


def test_delivered_report_is_applied_and_recorded(
    session_factory: sessionmaker[Session],
) -> None:
    message = _sent_message(session_factory)

    outcome = _use_case(session_factory).execute(
        _report("delivered"), RECEIVED_AT, allow_retry=True
    )

    assert outcome is ProcessStatusOutcome.APPLIED
    assert _status(session_factory, message.id) is MessageStatus.DELIVERED
    events = _events(session_factory)
    assert [event.applied for event in events] == [True]


def test_undelivered_report_persists_the_carrier_error_code(
    session_factory: sessionmaker[Session],
) -> None:
    message = _sent_message(session_factory)

    outcome = _use_case(session_factory).execute(
        _report("undelivered", error_code="30005"), RECEIVED_AT, allow_retry=True
    )

    assert outcome is ProcessStatusOutcome.APPLIED
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        stored = uow.messages.get(message.id)
        assert stored is not None
        assert stored.status is MessageStatus.UNDELIVERED
        assert stored.provider_error_code == "30005"


def test_duplicate_report_is_recorded_but_not_applied(
    session_factory: sessionmaker[Session],
) -> None:
    message = _sent_message(session_factory)
    use_case = _use_case(session_factory)

    first = use_case.execute(_report("delivered"), RECEIVED_AT, allow_retry=True)
    second = use_case.execute(_report("delivered"), RECEIVED_AT, allow_retry=True)

    assert (first, second) == (ProcessStatusOutcome.APPLIED, ProcessStatusOutcome.IGNORED)
    assert _status(session_factory, message.id) is MessageStatus.DELIVERED
    assert [event.applied for event in _events(session_factory)] == [True, False]


def test_out_of_order_report_never_regresses_the_state(
    session_factory: sessionmaker[Session],
) -> None:
    message = _sent_message(session_factory)
    use_case = _use_case(session_factory)

    use_case.execute(_report("delivered"), RECEIVED_AT, allow_retry=True)
    late = use_case.execute(_report("undelivered"), RECEIVED_AT, allow_retry=True)

    assert late is ProcessStatusOutcome.IGNORED
    assert _status(session_factory, message.id) is MessageStatus.DELIVERED


def test_non_terminal_provider_status_is_recorded_only(
    session_factory: sessionmaker[Session],
) -> None:
    message = _sent_message(session_factory)

    outcome = _use_case(session_factory).execute(_report("sent"), RECEIVED_AT, allow_retry=True)

    assert outcome is ProcessStatusOutcome.IGNORED
    assert _status(session_factory, message.id) is MessageStatus.SENT
    assert [event.applied for event in _events(session_factory)] == [False]


def test_unknown_sid_retries_then_records_unmatched(
    session_factory: sessionmaker[Session],
) -> None:
    use_case = _use_case(session_factory)

    retry = use_case.execute(_report("delivered"), RECEIVED_AT, allow_retry=True)
    assert retry is ProcessStatusOutcome.NOT_FOUND_RETRY
    assert _events(session_factory) == []  # nothing recorded while retrying

    final = use_case.execute(_report("delivered"), RECEIVED_AT, allow_retry=False)
    assert final is ProcessStatusOutcome.UNMATCHED_RECORDED
    assert [event.applied for event in _events(session_factory)] == [False]


def test_malformed_payload_never_becomes_a_report() -> None:
    # A payload without a SID cannot be attributed to any message: the parser rejects it and
    # the caller reports INVALID without ever reaching the use case.
    assert parse_status_report({"MessageStatus": "delivered"}) is None


def test_body_is_stripped_from_the_persisted_payload(
    session_factory: sessionmaker[Session],
) -> None:
    _sent_message(session_factory)

    report = _parse({**_params("delivered"), "Body": "sensitive text"})
    _use_case(session_factory).execute(report, RECEIVED_AT, allow_retry=True)

    events = _events(session_factory)
    assert len(events) == 1
    assert "Body" not in events[0].payload
