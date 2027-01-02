"""Exercise the deployment command and both queues on disposable PostgreSQL."""
import os
import subprocess
import sys
from itertools import product
from pathlib import Path

import pytest
from psycopg.errors import InsufficientPrivilege
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

from backend_core.config import MessagingConfig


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
def admin(require_pgmq, fresh_postgres_engine):
    owner = create_engine(fresh_postgres_engine.url.set(username="postgres"))
    try:
        yield owner
    finally:
        owner.dispose()


def _setup(admin, **overrides):
    env = os.environ.copy()
    for field in MessagingConfig.model_fields.values():
        env.pop(field.alias, None)
    env.update(DATABASE_URL=admin.url.render_as_string(hide_password=False), **overrides)
    return subprocess.run(
        [sys.executable, "-B", "-m", "migrations.database.setup_pgmq"],
        cwd=Path(__file__).resolve().parents[4], env=env, capture_output=True, text=True, timeout=30,
    )


def test_setup_creates_durable_queues_and_allows_message_delivery(admin, fresh_postgres_engine):
    result = _setup(admin)
    assert result.returncode == 0, result.stderr
    with admin.connect() as connection:
        tables = connection.execute(text("""
            SELECT relname, relpersistence FROM pg_class
            WHERE relnamespace = 'pgmq'::regnamespace AND relkind = 'r' AND relname <> 'meta'
        """)).all()
        assert {row.relname: row.relpersistence for row in tables} == {
            "q_ticket_execution": "p", "a_ticket_execution": "p",
            "q_ticket_events": "p", "a_ticket_events": "p",
        }

    send = text("SELECT pgmq.send(:queue, jsonb_build_object('test', true))")
    read = text("SELECT * FROM pgmq.read(:queue, 30, 1)")
    acknowledgements = (
        text("SELECT pgmq.delete(:queue, :id)"),
        text("SELECT pgmq.archive(:queue, :id)"),
    )
    for queue, acknowledge in product(("ticket_execution", "ticket_events"), acknowledgements):
        params = {"queue": queue}
        with fresh_postgres_engine.connect() as app:
            app.execute(send, params)
            app.rollback()
            assert app.execute(read, params).first() is None
            message_id = app.scalar(send, params)
            app.commit()

        with fresh_postgres_engine.begin() as app:
            message = app.execute(read, params).one()
            assert message.msg_id == message_id
            assert message.message == {"test": True}
            assert app.execute(read, params).first() is None
            assert app.scalar(acknowledge, {**params, "id": message_id})

        with fresh_postgres_engine.connect() as app:
            assert not app.scalar(acknowledge, {**params, "id": message_id})


def test_setup_limits_access_to_the_selected_queues(admin, fresh_postgres_engine):
    with admin.begin() as connection:
        connection.execute(text("CREATE EXTENSION pgmq"))
        connection.execute(text("SELECT pgmq.create('unrelated')"))
        connection.execute(text("SELECT pgmq.create('ticket_events')"))
        connection.execute(text("GRANT SELECT ON pgmq.q_unrelated TO neatjoy_migrator"))
        connection.execute(text("GRANT SELECT ON pgmq.q_ticket_events TO PUBLIC"))
        connection.execute(text("GRANT SELECT ON pgmq.a_ticket_events TO authenticated"))
    result = _setup(admin)
    assert result.returncode == 0, result.stderr
    with fresh_postgres_engine.connect() as app:
        assert app.scalar(text("SELECT has_table_privilege('neatjoy_migrator', 'pgmq.q_unrelated', 'SELECT')"))
        for role in ("anon", "authenticated", "service_role", "neatjoy_migrator"):
            assert not app.scalar(text("""
                SELECT has_schema_privilege(:role, 'pgmq', 'USAGE')
                    OR has_table_privilege(:role, 'pgmq.q_ticket_events', 'SELECT')
                    OR has_table_privilege(:role, 'pgmq.a_ticket_events', 'SELECT')
            """), {"role": role})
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


def test_rerun_preserves_messages_and_restores_grants_on_custom_queues(admin, fresh_postgres_engine):
    names = {"PGMQ_EXECUTION_QUEUE": "custom_execution", "PGMQ_EVENTS_QUEUE": "custom_events"}
    result = _setup(admin, **names)
    assert result.returncode == 0, result.stderr
    with fresh_postgres_engine.begin() as app:
        pending = app.scalar(text("SELECT pgmq.send('custom_execution', '{}'::jsonb)"))
        archived = app.scalar(text("SELECT pgmq.send('custom_events', '{}'::jsonb)"))
        assert app.scalar(text("SELECT pgmq.archive('custom_events', :id)"), {"id": archived})
    with admin.begin() as connection:
        connection.execute(text("REVOKE SELECT ON pgmq.q_custom_execution FROM neatjoy_app"))
        connection.execute(text("GRANT SELECT ON pgmq.a_custom_events TO neatjoy_app"))

    result = _setup(admin, **names)
    assert result.returncode == 0, result.stderr
    with fresh_postgres_engine.connect() as app:
        assert app.scalar(text("SELECT msg_id FROM pgmq.read('custom_execution', 30, 1)")) == pending
        assert app.scalar(text("SELECT msg_id FROM pgmq.a_custom_events")) == archived
        assert not app.scalar(text("SELECT has_column_privilege('pgmq.a_custom_events', 'message', 'SELECT')"))
    with admin.connect() as connection:
        assert set(connection.scalars(text("SELECT queue_name FROM pgmq.meta"))) == set(names.values())


def test_incompatible_queue_rolls_back_setup_without_replacing_it(admin):
    with admin.begin() as connection:
        connection.execute(text("CREATE EXTENSION pgmq"))
        connection.execute(text("SELECT pgmq.create_unlogged('ticket_events')"))
        pending = connection.scalar(text("SELECT pgmq.send('ticket_events', '{}'::jsonb)"))

    result = _setup(admin)
    assert result.returncode == 1
    assert "ticket_events" in result.stderr and "Traceback" not in result.stderr
    with admin.connect() as connection:
        assert connection.scalars(text("SELECT queue_name FROM pgmq.meta")).all() == ["ticket_events"]
        assert connection.scalar(text("SELECT msg_id FROM pgmq.q_ticket_events")) == pending
        assert not connection.scalar(text("SELECT has_schema_privilege('neatjoy_app', 'pgmq', 'USAGE')"))
