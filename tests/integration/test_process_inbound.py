"""ProcessInboundMessage against real Postgres: STOP revokes and cancels pending, START
re-grants, HELP replies (behind the flag), duplicates are no-ops, non-keywords are stored.

Reports are built by running Twilio payloads through the real Twilio parser, so these tests
cover the parser/use-case pair rather than a hand-built report."""

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from sms.adapters.outbound.persistence.models import (
    ConsentEventRow,
    InboundMessageRow,
    MessageRow,
)
from sms.adapters.outbound.persistence.uow import SqlAlchemyUnitOfWork
from sms.adapters.outbound.twilio.events import parse_inbound_report
from sms.application.dispatch_message import AUTO_REPLY_REQUESTER
from sms.application.process_inbound_message import (
    InboundConfig,
    ProcessInboundMessage,
    ProcessInboundOutcome,
)
from sms.domain.model.consent import ConsentStatus
from sms.domain.model.ids import MessageId
from sms.domain.model.message import MessageStatus
from sms.domain.model.phone import PhoneNumber
from sms.domain.model.provider_events import ProviderInboundReport
from tests.integration.conftest import append_consent_event
from tests.unit.helpers import NOW, FixedClock, build_message

USER = PhoneNumber("+14155552671")
OUR_NUMBER = PhoneNumber("+14155552672")
RECEIVED_AT = NOW + timedelta(minutes=1)


class RecordingSendQueue:
    def __init__(self) -> None:
        self.enqueued: list[MessageId] = []

    def enqueue_dispatch(self, message_id: MessageId) -> None:
        self.enqueued.append(message_id)


def _use_case(
    session_factory: sessionmaker[Session],
    queue: RecordingSendQueue,
    *,
    auto_replies: bool = False,
) -> ProcessInboundMessage:
    return ProcessInboundMessage(
        uow=SqlAlchemyUnitOfWork(session_factory),
        clock=FixedClock(RECEIVED_AT),
        queue=queue,
        config=InboundConfig(
            auto_replies_enabled=auto_replies,
            help_reply_text="Help text. Reply STOP to unsubscribe.",
            start_reply_text="Welcome back.",
            price_per_segment_usd=Decimal("0.0079"),
        ),
    )


def _params(body: str, sid: str = "SMin0001") -> dict[str, str]:
    return {"MessageSid": sid, "From": USER.value, "To": OUR_NUMBER.value, "Body": body}


def _report(body: str, sid: str = "SMin0001") -> ProviderInboundReport:
    report = parse_inbound_report(_params(body, sid))
    assert report is not None
    return report


def _consent_status(session_factory: sessionmaker[Session]) -> ConsentStatus:
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        return uow.consents.current_status(USER)


def _auto_replies(session_factory: sessionmaker[Session]) -> list[MessageRow]:
    with session_factory() as session:
        return list(
            session.scalars(select(MessageRow).where(MessageRow.requester == AUTO_REPLY_REQUESTER))
        )


class TestStop:
    def test_revokes_consent_immediately_and_cancels_pending(
        self, session_factory: sessionmaker[Session]
    ) -> None:
        # occurred_at=NOW: the fixture grant must predate the fixed-clock revocation below.
        append_consent_event(session_factory, occurred_at=NOW)
        held = build_message(idempotency_key="held", scheduled_at=NOW + timedelta(hours=3))
        with SqlAlchemyUnitOfWork(session_factory) as uow:
            uow.messages.add(held)
            uow.commit()
        queue = RecordingSendQueue()

        outcome = _use_case(session_factory, queue).execute(_report(" Stop "), RECEIVED_AT)

        assert outcome is ProcessInboundOutcome.OPTED_OUT
        assert _consent_status(session_factory) is ConsentStatus.REVOKED
        with SqlAlchemyUnitOfWork(session_factory) as uow:
            canceled = uow.messages.get(held.id)
            assert canceled is not None
            assert canceled.status is MessageStatus.CANCELED
        # No STOP confirmation from us (Twilio's opt-out handling replies; D-018).
        assert queue.enqueued == []
        assert _auto_replies(session_factory) == []

    def test_records_the_keyword_and_audit_trail(
        self, session_factory: sessionmaker[Session]
    ) -> None:
        _use_case(session_factory, RecordingSendQueue()).execute(_report("STOPALL"), RECEIVED_AT)
        with session_factory() as session:
            inbound = session.scalars(select(InboundMessageRow)).one()
            assert inbound.matched_keyword == "stop"
            assert inbound.processed_at is not None
            consent = session.scalars(select(ConsentEventRow)).one()
            assert consent.kind == "revoked"
            assert consent.channel == "sms_keyword"
            assert consent.consent_text == "STOPALL"
            assert consent.actor == "inbound:SMin0001"

    def test_duplicate_webhook_is_a_noop(self, session_factory: sessionmaker[Session]) -> None:
        queue = RecordingSendQueue()
        use_case = _use_case(session_factory, queue)

        first = use_case.execute(_report("STOP"), RECEIVED_AT)
        second = use_case.execute(_report("STOP"), RECEIVED_AT)

        assert (first, second) == (
            ProcessInboundOutcome.OPTED_OUT,
            ProcessInboundOutcome.DUPLICATE,
        )
        with session_factory() as session:
            assert len(list(session.scalars(select(ConsentEventRow)))) == 1


class TestStart:
    def test_regrants_consent_after_stop(self, session_factory: sessionmaker[Session]) -> None:
        use_case = _use_case(session_factory, RecordingSendQueue())
        use_case.execute(_report("STOP", sid="SMin0001"), RECEIVED_AT)
        outcome = use_case.execute(_report("start", sid="SMin0002"), RECEIVED_AT)

        assert outcome is ProcessInboundOutcome.OPTED_IN
        assert _consent_status(session_factory) is ConsentStatus.GRANTED

    def test_reply_is_sent_when_enabled(self, session_factory: sessionmaker[Session]) -> None:
        queue = RecordingSendQueue()
        _use_case(session_factory, queue, auto_replies=True).execute(_report("START"), RECEIVED_AT)
        replies = _auto_replies(session_factory)
        assert len(replies) == 1
        assert replies[0].body == "Welcome back."
        assert queue.enqueued == [MessageId(replies[0].id)]


class TestHelp:
    def test_reply_when_enabled_is_urgent_and_from_the_texted_number(
        self, session_factory: sessionmaker[Session]
    ) -> None:
        queue = RecordingSendQueue()
        outcome = _use_case(session_factory, queue, auto_replies=True).execute(
            _report("Info"), RECEIVED_AT
        )

        assert outcome is ProcessInboundOutcome.HELP_HANDLED
        replies = _auto_replies(session_factory)
        assert len(replies) == 1
        reply = replies[0]
        assert reply.to_number == USER.value
        assert reply.from_number == OUR_NUMBER.value
        assert reply.urgent is True
        assert reply.idempotency_key == "auto-reply:SMin0001"
        assert queue.enqueued == [MessageId(reply.id)]
        assert _consent_status(session_factory) is ConsentStatus.NONE  # no consent change

    def test_no_reply_when_disabled(self, session_factory: sessionmaker[Session]) -> None:
        queue = RecordingSendQueue()
        outcome = _use_case(session_factory, queue).execute(_report("HELP"), RECEIVED_AT)
        assert outcome is ProcessInboundOutcome.HELP_HANDLED
        assert queue.enqueued == []
        assert _auto_replies(session_factory) == []


class TestNonKeyword:
    def test_is_stored_without_any_side_effect(
        self, session_factory: sessionmaker[Session]
    ) -> None:
        queue = RecordingSendQueue()
        outcome = _use_case(session_factory, queue, auto_replies=True).execute(
            _report("please stop"), RECEIVED_AT
        )

        assert outcome is ProcessInboundOutcome.STORED
        assert queue.enqueued == []
        assert _consent_status(session_factory) is ConsentStatus.NONE
        with session_factory() as session:
            inbound = session.scalars(select(InboundMessageRow)).one()
            assert inbound.matched_keyword is None
            assert inbound.body == "please stop"


class TestInvalid:
    """Malformed payloads are stopped by the parser: they never become a report, so the use
    case is never reached and nothing is persisted."""

    def test_missing_fields_never_become_a_report(self) -> None:
        assert parse_inbound_report({"MessageSid": "SMx", "From": USER.value}) is None

    def test_unparseable_sender_never_becomes_a_report(self) -> None:
        assert parse_inbound_report({**_params("STOP"), "From": "not-a-number"}) is None

    def test_foreign_sender_is_parsed_rather_than_dropped(self) -> None:
        """Behaviour change from D-019: the drop was a side effect of the +1-only value
        object, not a policy. Honouring a STOP from an unexpected country beats discarding
        it, and a foreign number has to survive parsing now that Brazil is in scope."""
        report = parse_inbound_report({**_params("STOP"), "From": "+447911123456"})
        assert report is not None
        assert report.from_number.country_code == 44


def test_auto_reply_is_suppressed_for_an_unserved_country(
    session_factory: sessionmaker[Session],
) -> None:
    """An auto-reply is a real outbound message that skips SendMessage, so it would otherwise
    bypass the destination-scope gate entirely — a HELP from an unserved country would trigger
    an international send (D-026). The inbound itself is still recorded."""
    queue = RecordingSendQueue()
    use_case = _use_case(session_factory, queue, auto_replies=True)
    report = parse_inbound_report({**_params("HELP"), "From": "+447911123456"})
    assert report is not None

    outcome = use_case.execute(report, received_at=NOW)

    assert outcome is ProcessInboundOutcome.HELP_HANDLED
    assert queue.enqueued == []  # nothing sent abroad
    with SqlAlchemyUnitOfWork(session_factory) as uow:
        assert uow.messages.list_pending_for(report.from_number, limit=10) == []
