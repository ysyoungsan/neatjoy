import os
from contextlib import contextmanager
from functools import partial
from pathlib import Path

import pytest
from dotenv import dotenv_values
from sqlalchemy import create_engine, text, URL
from sqlalchemy.orm import Session

from backend_core.config import DEFAULT_MESSAGING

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
def shared_postgres_engine():
    """A committed run always gets its own cluster, never the development DB."""
    isolated = (
        os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") == "1"
        or bool(os.getenv("NEATJOY_TEST_POSTGRES_IMAGE"))
    )
    yield from _test_engine(disposable=isolated)


@pytest.fixture(scope="session")
def postgres_engine(shared_postgres_engine):
    return shared_postgres_engine


@pytest.fixture
def queue_config():
    """Override for custom queues or an unconfigured database."""
    return DEFAULT_MESSAGING


@pytest.fixture(scope="session")
def require_pgmq(request):
    """Probe the installed server once, before tests request their own fresh clusters."""
    if not os.getenv("NEATJOY_TEST_POSTGRES_IMAGE"):
        engine = request.getfixturevalue("shared_postgres_engine")
        with engine.connect() as connection:
            if not connection.scalar(text("SELECT EXISTS (SELECT FROM pg_extension WHERE extname = 'pgmq')")):
                pytest.skip("Use the Supabase PostgreSQL test image for tests that publish messages")


@pytest.fixture
def fresh_postgres_engine(queue_config):
    """Isolate committed tests that depend on the complete set of Tickets or rule versions."""
    yield from _test_engine(disposable=True, queue_config=queue_config)


@pytest.fixture
def owner_admin(fresh_postgres_engine):
    """Only the disposable cluster shares a temporary password across test roles."""
    migrator = create_engine(fresh_postgres_engine.url.set(username="neatjoy_migrator"))
    try:
        with Session(migrator) as session:
            yield session
    finally:
        migrator.dispose()


def _test_engine(*, disposable, queue_config=DEFAULT_MESSAGING):
    with (DisposablePostgres().app_url() if disposable else _local_app_url()) as database_url:
        if database_url.host != "127.0.0.1" or (not disposable and database_url.port != 55322):
            raise ValueError("Local PostgreSQL database required")
        if disposable and queue_config is not None:
            _setup_queues(database_url, queue_config)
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


def _setup_queues(database_url, config):
    from migrations.database.setup_pgmq import PgmqSetup

    admin = create_engine(database_url.set(username="postgres"))
    try:
        if not os.getenv("NEATJOY_TEST_POSTGRES_IMAGE"):
            with admin.connect() as connection:
                if not connection.scalar(text("SELECT EXISTS (SELECT FROM pg_available_extensions WHERE name='pgmq')")):
                    return  # Plain PostgreSQL can still run tests that do not publish.
        PgmqSetup(config).run(admin)
    finally:
        admin.dispose()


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
