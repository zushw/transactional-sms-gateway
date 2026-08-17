"""Alembic environment. URL resolution order: programmatic ``sqlalchemy.url`` (tests),
then the ``SMS_DATABASE_URL`` environment variable (compose/production)."""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import create_engine

from sms.adapters.outbound.persistence.models import Base

config = context.config
target_metadata = Base.metadata


def _database_url() -> str:
    url = config.get_main_option("sqlalchemy.url")
    if url:
        return url
    env_url = os.environ.get("SMS_DATABASE_URL")
    if env_url:
        return env_url
    raise RuntimeError("Set SMS_DATABASE_URL (or sqlalchemy.url) to run migrations")


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_database_url())
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
