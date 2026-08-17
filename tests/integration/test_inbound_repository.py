import uuid
from datetime import UTC, datetime

from sqlalchemy.orm import Session, sessionmaker

from sms.adapters.outbound.persistence.uow import SqlAlchemyUnitOfWork
from sms.domain.model.inbound import InboundMessage, Keyword
from sms.domain.model.phone import PhoneNumber

NOW = datetime(2026, 8, 13, 15, 0, tzinfo=UTC)


def _inbound(provider_sid: str) -> InboundMessage:
    return InboundMessage(
        id=uuid.uuid4(),
        provider="twilio",
        provider_sid=provider_sid,
        from_number=PhoneNumber("+14155552671"),
        to_number=PhoneNumber("+14155552672"),
        body="STOP",
        matched_keyword=Keyword.STOP,
        received_at=NOW,
        processed_at=None,
        body_purged_at=None,
    )


def test_first_insert_succeeds_and_duplicate_sid_is_ignored(
    session_factory: sessionmaker[Session],
) -> None:
    uow = SqlAlchemyUnitOfWork(session_factory)
    with uow:
        assert uow.inbounds.add_if_absent(_inbound("SMdup")) is True
        uow.commit()

    # Same provider SID delivered again (duplicate webhook): insert is a no-op.
    with uow:
        assert uow.inbounds.add_if_absent(_inbound("SMdup")) is False
        uow.commit()
