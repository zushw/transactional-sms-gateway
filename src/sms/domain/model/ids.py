"""Identifier value objects."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sms.domain.errors import InvalidIdempotencyKeyError

IDEMPOTENCY_KEY_MAX_LENGTH = 255


@dataclass(frozen=True, slots=True)
class MessageId:
    value: uuid.UUID

    @classmethod
    def new(cls) -> MessageId:
        return cls(uuid.uuid4())

    def __str__(self) -> str:
        return str(self.value)


@dataclass(frozen=True, slots=True)
class IdempotencyKey:
    value: str

    def __post_init__(self) -> None:
        if not self.value or self.value != self.value.strip():
            raise InvalidIdempotencyKeyError(
                "Idempotency key must be non-empty without leading/trailing whitespace"
            )
        if len(self.value) > IDEMPOTENCY_KEY_MAX_LENGTH:
            raise InvalidIdempotencyKeyError(
                f"Idempotency key must have at most {IDEMPOTENCY_KEY_MAX_LENGTH} characters",
                {"length": len(self.value)},
            )

    def __str__(self) -> str:
        return self.value
