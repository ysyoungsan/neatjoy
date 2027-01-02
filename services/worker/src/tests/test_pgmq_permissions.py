"""Check PGMQ with real database roles, only on a disposable cluster."""
import os
from itertools import product
from pathlib import Path

import pytest
from psycopg.errors import InsufficientPrivilege
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1",
    reason="PGMQ setup requires disposable PostgreSQL",
)


@pytest.fixture(scope="module")
def require_pgmq(postgres_engine):
    with postgres_engine.connect() as connection:
        available = connection.scalar(text(
            "SELECT default_version FROM pg_available_extensions WHERE name = 'pgmq'"
        ))
    if not available:
        if os.getenv("NEATJOY_TEST_POSTGRES_IMAGE"):
            pytest.fail("The selected PostgreSQL image does not include PGMQ")
        pytest.skip("Use the Supabase PostgreSQL test image to run PGMQ tests")


@pytest.fixture
def queues(require_pgmq, fresh_postgres_engine):
    """The Supabase administrator owns the extension and its queues."""
    grants = Path(__file__).resolve().parents[4] / "infra/pgmq-permissions.sql"
    owner = create_engine(fresh_postgres_engine.url.set(username="postgres"))
    try:
        with owner.begin() as connection:
            connection.execute(text("CREATE EXTENSION pgmq"))
            for name in ("ticket_execution", "ticket_events", "unrelated"):
                connection.execute(text("SELECT pgmq.create(:name)"), {"name": name})

            connection.exec_driver_sql(grants.read_text(encoding="utf-8"))
    finally:
        owner.dispose()
    return fresh_postgres_engine


def test_app_can_send_read_and_acknowledge(queues):
    send = text("SELECT pgmq.send(:queue, jsonb_build_object('test', true))")
    read = text("SELECT * FROM pgmq.read(:queue, 30, 1)")
    acknowledgements = (
        text("SELECT pgmq.delete(:queue, :id)"),
        text("SELECT pgmq.archive(:queue, :id)"),
    )
    for queue, acknowledge in product(("ticket_execution", "ticket_events"), acknowledgements):
        params = {"queue": queue}
        with queues.connect() as app:
            app.execute(send, params)
            app.rollback()
            assert app.execute(read, params).first() is None
            message_id = app.scalar(send, params)
            app.commit()

        with queues.begin() as app:
            message = app.execute(read, params).one()
            assert message.msg_id == message_id
            assert message.message == {"test": True}
            assert app.execute(read, params).first() is None
            assert app.scalar(acknowledge, {**params, "id": message_id})

        with queues.connect() as app:
            assert not app.scalar(acknowledge, {**params, "id": message_id})


def test_queue_permissions_are_limited(queues):
    with queues.connect() as app:
        for role in ("anon", "authenticated", "service_role", "neatjoy_migrator"):
            assert not app.scalar(
                text("SELECT has_schema_privilege(:role, 'pgmq', 'USAGE')"), {"role": role},
            )
        for statement in (
            "SELECT pgmq.create('forbidden')",
            "SELECT pgmq.drop_queue('ticket_execution')",
            "SELECT pgmq.purge_queue('ticket_events')",
            "SELECT * FROM pgmq.meta",
            "SELECT pgmq.send('unrelated', '{}'::jsonb)",
            "SELECT * FROM pgmq.read('unrelated', 30, 1)",
            "UPDATE pgmq.q_ticket_execution SET message = '{}'::jsonb",
            "SELECT message FROM pgmq.a_ticket_events",
        ):
            with pytest.raises(ProgrammingError) as error:
                app.execute(text(statement))
            assert isinstance(error.value.orig, InsufficientPrivilege)
            app.rollback()
