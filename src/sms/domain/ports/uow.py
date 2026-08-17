"""Unit-of-work port: one transaction boundary per use case."""

from __future__ import annotations

from types import TracebackType
from typing import Protocol

from sms.domain.ports.repositories import (
    ConsentRepository,
    InboundRepository,
    MessageRepository,
    ProviderEventRepository,
)


class UnitOfWork(Protocol):
    @property
    def messages(self) -> MessageRepository: ...

    @property
    def consents(self) -> ConsentRepository: ...

    @property
    def inbounds(self) -> InboundRepository: ...

    @property
    def provider_events(self) -> ProviderEventRepository: ...

    def __enter__(self) -> UnitOfWork: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Rolls back anything uncommitted and releases the underlying resources."""
        ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...
