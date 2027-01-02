import os
from contextlib import contextmanager
from functools import partial
from pathlib import Path

import pytest
from dotenv import dotenv_values
from sqlalchemy import create_engine, text, URL
from sqlalchemy.orm import Session

from .disposable_postgres import DisposablePostgres


@contextmanager
def _local_app_url():
    project_root = Path(__file__).resolve().parents[4]

    password_variable = "LOCAL_SUPABASE_APP_PASSWORD"
    password = os.environ.get(password_variable) or dotenv_values(
        project_root / "infra" / "local" / ".env"
    ).get(password_variable)
    if not password:
        raise ValueError(f"Set {password_variable} in infra/local/.env")

    yield URL.create(
        drivername="postgresql+psycopg",
        username="neatjoy_app",
        password=password,
        host="127.0.0.1",
        port=55322,
        database="postgres",
    )


@pytest.fixture(scope="session")
def postgres_engine():
    """A committed run always gets its own cluster, never the development DB."""
    isolated = (
        os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") == "1"
        or bool(os.getenv("NEATJOY_TEST_POSTGRES_IMAGE"))
    )
    yield from _test_engine(disposable=isolated)


@pytest.fixture
def fresh_postgres_engine():
    """Isolate committed tests that depend on the complete set of Tickets or rule versions."""
    yield from _test_engine(disposable=True)


@pytest.fixture
def owner_admin(fresh_postgres_engine):
    """Only the disposable cluster shares a temporary password across test roles."""
    migrator = create_engine(fresh_postgres_engine.url.set(username="neatjoy_migrator"))
    try:
        with Session(migrator) as session:
            yield session
    finally:
        migrator.dispose()


def _test_engine(*, disposable):
    with (DisposablePostgres().app_url() if disposable else _local_app_url()) as database_url:
        if database_url.host != "127.0.0.1" or (not disposable and database_url.port != 55322):
            raise ValueError("Local PostgreSQL database required")
        engine = create_engine(database_url)

        try:
            # Verify the actual database login, not only the configured URL.
            with engine.connect() as connection:
                role, login, database = connection.execute(
                    text("SELECT current_user, session_user, current_database()")
                ).one()
                if role != "neatjoy_app" or login != role or database != "postgres":
                    raise RuntimeError("Unexpected local PostgreSQL role or database")
            yield engine
        finally:
            engine.dispose()


@pytest.fixture
def sessions(db_session):
    """Provide fresh service sessions inside one rollback-isolated test."""
    return partial(Session, db_session.get_bind(), join_transaction_mode="create_savepoint")


@pytest.fixture
def db_session(postgres_engine):
    with postgres_engine.connect() as connection:

        transaction = connection.begin()

        try:
            with Session(
                bind=connection,
                join_transaction_mode="create_savepoint",
            ) as session:

                yield session

        finally:
            if transaction.is_active:
                transaction.rollback()
