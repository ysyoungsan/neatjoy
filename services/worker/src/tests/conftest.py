import os
from contextlib import contextmanager
from pathlib import Path

import pytest
from dotenv import load_dotenv
from sqlalchemy import create_engine, text, URL
from sqlalchemy.orm import Session


@contextmanager
def _local_postgres_engine(username, password_variable):
    project_root = Path(__file__).resolve().parents[4]

    load_dotenv(
        project_root / "infra" / "local" / ".env"
    )

    password = os.environ.get(password_variable)
    if not password:
        raise ValueError(f"Set {password_variable} in infra/local/.env")

    database_url = URL.create(
        drivername="postgresql+psycopg",
        username=username,
        password=password,
        host="127.0.0.1",
        port=55322,
        database="postgres",
    )

    # Protect against connecting to a remote database.
    if (
        database_url.get_backend_name() != "postgresql"
        or database_url.host not in ("127.0.0.1", "localhost")
        or database_url.port != 55322
        or database_url.database != "postgres"
    ):
        raise ValueError("Local PostgreSQL database required")

    engine = create_engine(database_url)

    try:
        # Verify the actual database login, not only the configured URL.
        with engine.connect() as connection:
            role, login, database = connection.execute(
                text("SELECT current_user, session_user, current_database()")
            ).one()
            if role != username or login != username or database != "postgres":
                raise RuntimeError("Unexpected local PostgreSQL role or database")
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="session")
def postgres_engine():
    """Execute application tests using the actual application role."""
    with _local_postgres_engine(
        "neatjoy_app", "LOCAL_SUPABASE_APP_PASSWORD"
    ) as engine:
        yield engine


@pytest.fixture(scope="session")
def concurrency_cleanup_engine():
    """Use the local table owner solely for committed-data cleanup."""
    with _local_postgres_engine(
        "neatjoy_migrator", "LOCAL_SUPABASE_MIGRATOR_PASSWORD"
    ) as engine:
        yield engine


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