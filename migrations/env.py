"""Alembic environment for the member-space platform (stand-in schema).

The real application migration tree lives in the application repository; this
tree mirrors its shape (additive revisions, real ``downgrade()``) so that the
deployment pipeline can be exercised end to end against a real PostgreSQL.

The database URL is only ever read from the environment: no credential is
committed, and the deployment script passes it through untouched.
"""

from __future__ import annotations

import os
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine, pool

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

DATABASE_URL = os.environ.get("LAB_DATABASE_URL", "").strip()
if not DATABASE_URL:
    raise SystemExit("LAB_DATABASE_URL is required to run alembic")


def run_migrations_offline() -> None:
    context.configure(url=DATABASE_URL, literal_binds=True, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(DATABASE_URL, poolclass=pool.NullPool, future=True)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=None, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
