"""SQLAlchemy unit of work: one session/transaction per use case."""

from __future__ import annotations

from types import TracebackType
from typing import Self

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from sms.adapters.outbound.persistence.repositories import (
    PostgresConsentRepository,
    PostgresInboundRepository,
    PostgresMessageRepository,
    PostgresProviderEventRepository,
)
from sms.domain.errors import DuplicateIdempotencyKeyError


class SqlAlchemyUnitOfWork:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory
        self._session: Session | None = None

    @property
    def messages(self) -> PostgresMessageRepository:
        return PostgresMessageRepository(self._require_session())

    @property
    def consents(self) -> PostgresConsentRepository:
        return PostgresConsentRepository(self._require_session())

    @property
    def inbounds(self) -> PostgresInboundRepository:
        return PostgresInboundRepository(self._require_session())

    @property
    def provider_events(self) -> PostgresProviderEventRepository:
        return PostgresProviderEventRepository(self._require_session())

    def __enter__(self) -> Self:
        self._session = self._session_factory()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        session = self._require_session()
        try:
            if exc_type is not None:
                session.rollback()
        finally:
            session.close()
            self._session = None

    def commit(self) -> None:
        session = self._require_session()
        try:
            session.commit()
        except IntegrityError as exc:
            session.rollback()
            # Translate the infrastructure exception into the typed domain error so the
            # application layer never touches SQLAlchemy.
            if "uq_messages_idempotency_key" in str(exc.orig):
                raise DuplicateIdempotencyKeyError("Idempotency key was already used") from exc
            raise

    def rollback(self) -> None:
        self._require_session().rollback()

    def _require_session(self) -> Session:
        if self._session is None:
            raise RuntimeError("UnitOfWork used outside of a 'with' block")
        return self._session
