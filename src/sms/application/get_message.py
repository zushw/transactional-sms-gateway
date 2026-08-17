"""Read one message by id (status polling by the calling services)."""

from __future__ import annotations

from sms.domain.model.ids import MessageId
from sms.domain.model.message import Message
from sms.domain.ports.uow import UnitOfWork


class GetMessage:
    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    def execute(self, message_id: MessageId) -> Message | None:
        with self._uow as uow:
            return uow.messages.get(message_id)
