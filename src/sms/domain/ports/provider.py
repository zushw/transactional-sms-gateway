"""SMS provider port."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from sms.domain.model.body import MessageBody
from sms.domain.model.phone import PhoneNumber


@dataclass(frozen=True, slots=True)
class ProviderSendResult:
    provider_sid: str


class SmsProvider(Protocol):
    def send(
        self, *, to: PhoneNumber, from_number: PhoneNumber, body: MessageBody
    ) -> ProviderSendResult:
        """Submit one message to the provider.

        Raises ``TransientProviderError`` (retryable: 5xx/timeout/429) or
        ``PermanentProviderError`` (never retried: carrier rejection, invalid number, block).
        Retry policy lives in the worker task, not in implementations.
        """
        ...
