import os
import secrets
import shutil
import socket
import subprocess
import sys
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
import pytest
from dotenv import dotenv_values
from psycopg import sql
from sqlalchemy import create_engine, text, URL
from sqlalchemy.orm import Session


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


@contextmanager
def _disposable_app_url():
    """Run committed tests on a fresh cluster. Immutable rows cannot be deleted."""
    if not all(shutil.which(command) for command in ("initdb", "pg_ctl")):
        pytest.fail("Add the PostgreSQL server bin directory to PATH for concurrency tests")
    with TemporaryDirectory(prefix="neatjoy-pg-") as directory:
        root = Path(directory)
        data = root / "data"
        password = secrets.token_hex(24)
        password_file = root / "password"
        password_file.write_text(password + "\n", encoding="ascii")

        def pg(command, *args):
            subprocess.run([command, "-D", data, *args], check=True)

        pg("initdb", "-U", "postgres", "-E", "UTF8", "--locale=C",
           "--auth=scram-sha-256", "--pwfile", password_file, "--no-sync")
        password_file.unlink()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = URL.create("postgresql+psycopg", host="127.0.0.1", port=port,
                         username="postgres", password=password, database="postgres")
        pg("pg_ctl", "-w", "-l", root / "server.log", "-o", f"-h 127.0.0.1 -p {port}", "start")
        try:
            with psycopg.connect(host=url.host, port=port, dbname=url.database,
                                 user=url.username, password=password, autocommit=True) as admin:
                for role in ("anon", "authenticated", "service_role"):
                    admin.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
                for role in ("neatjoy_migrator", "neatjoy_app"):
                    admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                        sql.Identifier(role), sql.Literal(password),
                    ))
                admin.execute("GRANT CREATE ON DATABASE postgres TO neatjoy_migrator")
                admin.execute("GRANT CREATE ON SCHEMA public TO neatjoy_migrator")

            migrator = url.set(username="neatjoy_migrator")
            config = Path(__file__).resolve().parents[4] / "migrations/database/alembic.ini"
            subprocess.run(
                [sys.executable, "-m", "alembic", "-c", config, "upgrade", "head"],
                env={**os.environ, "DATABASE_URL": migrator.render_as_string(hide_password=False)},
                check=True,
            )
            yield url.set(username="neatjoy_app")
        finally:
            pg("pg_ctl", "-w", "-m", "fast", "stop")


@pytest.fixture(scope="session")
def postgres_engine():
    """A committed run always gets its own cluster, never the development DB."""
    yield from _test_engine(disposable=os.environ.get("NEATJOY_RUN_CONCURRENCY_TESTS") == "1")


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
    with (_disposable_app_url() if disposable else _local_app_url()) as database_url:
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
