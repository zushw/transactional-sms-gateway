"""In-memory SmsProvider used by 100% of the tests and by local dev without Twilio credentials.

Failures are scripted by queueing exceptions: the next ``send`` call raises the queued error
instead of succeeding — this is how tests exercise transient-vs-permanent retry behavior
without any network access.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from sms.domain.errors import ProviderError
from sms.domain.model.body import MessageBody
from sms.domain.model.phone import PhoneNumber
from sms.domain.ports.provider import ProviderSendResult


@dataclass(frozen=True, slots=True)
class FakeSentMessage:
    to: PhoneNumber
    from_number: PhoneNumber
    body: MessageBody
    provider_sid: str


@dataclass
class FakeSmsProvider:
    sent: list[FakeSentMessage] = field(default_factory=list)
    _queued_errors: deque[ProviderError] = field(default_factory=deque)
    _counter: int = 0

    def queue_error(self, error: ProviderError) -> None:
        """The next send() raises ``error`` instead of succeeding."""
        self._queued_errors.append(error)

    def send(
        self, *, to: PhoneNumber, from_number: PhoneNumber, body: MessageBody
    ) -> ProviderSendResult:
        if self._queued_errors:
            raise self._queued_errors.popleft()
        self._counter += 1
        sid = f"SMfake{self._counter:08d}"
        self.sent.append(
            FakeSentMessage(to=to, from_number=from_number, body=body, provider_sid=sid)
        )
        return ProviderSendResult(provider_sid=sid)
