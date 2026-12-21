import os
from pathlib import Path

import pytest
from dotenv import load_dotenv
from sqlalchemy import create_engine, URL
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session


@pytest.fixture(scope="session")
def postgres_engine():
    project_root = Path(__file__).resolve().parents[4]

    load_dotenv(
        project_root / "infra" / "local" / ".env"
    )

    from sqlalchemy import URL

    database_url = URL.create(
        drivername="postgresql+psycopg",
        username="neatjoy_migrator",
        password=os.environ["LOCAL_SUPABASE_MIGRATOR_PASSWORD"],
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
        yield engine
    finally:
        engine.dispose()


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