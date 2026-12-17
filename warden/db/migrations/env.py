"""Alembic environment: how migrations connect to Warden's Postgres.

The URL comes from warden.db.settings (environment, then .env), never from alembic.ini. Tests
point Alembic at a throwaway database by setting config.attributes["url"].

There is no target_metadata: migrations are written by hand as explicit SQL, so autogenerate
(diffing Python models against the database) is not used.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import URL, create_engine, pool

from warden.db.settings import database_url

config = context.config

# disable_existing_loggers=False: don't silence loggers that pytest or the app already set up.
if config.config_file_name is not None and not config.attributes.get("skip_logging_config"):
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def target_url() -> URL:
    url = config.attributes.get("url")
    return url if url is not None else database_url()


def run_migrations_offline() -> None:
    """`alembic upgrade head --sql`: print the SQL instead of running it."""
    context.configure(url=target_url(), literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # NullPool: one connection for this run, closed at the end (nothing left open in tests).
    engine = create_engine(target_url(), poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            # transaction_per_migration: each revision commits on its own, so a failure in
            # revision N leaves the database cleanly at N-1 (Postgres has transactional DDL).
            context.configure(connection=connection, transaction_per_migration=True)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
