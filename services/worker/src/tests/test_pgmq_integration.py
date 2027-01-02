"""Exercise the setup command and shared repository on disposable PostgreSQL."""
import os
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg.errors import InsufficientPrivilege
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker

from backend_core.config import MessagingConfig
from backend_core.repositories.pgmq import PgmqRepository
from backend_core.schemas.queue_message import (
    ApprovalDecided, ApprovalRequest, InputRequestMessage, InputResponded, TicketCreated, TicketStatusChanged,
)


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


@pytest.fixture
def queue_sessions(admin, fresh_postgres_engine):
    result = _setup(admin)
    assert result.returncode == 0, result.stderr
    return sessionmaker(fresh_postgres_engine)


def test_setup_creates_durable_queues_and_allows_message_delivery(admin, queue_sessions):
    with admin.connect() as connection:
        tables = connection.execute(text("""
            SELECT relname, relpersistence FROM pg_class
            WHERE relnamespace = 'pgmq'::regnamespace AND relkind = 'r' AND relname <> 'meta'
        """)).all()
        assert {row.relname: row.relpersistence for row in tables} == {
            "q_ticket_execution": "p", "a_ticket_execution": "p",
            "q_ticket_events": "p", "a_ticket_events": "p",
        }

    config = MessagingConfig(batch_size=2)
    ticket = {"schema_version": 1, "ticket_id": uuid4()}
    approval_id, input_id = uuid4(), uuid4()
    messages = {
        config.execution_queue: [
            TicketCreated(**ticket, message_type="ticket_created"),
            ApprovalDecided(**ticket, message_type="approval_decided", approval_id=approval_id),
            InputResponded(**ticket, message_type="input_responded", input_request_id=input_id),
        ],
        config.events_queue: [
            ApprovalRequest(**ticket, message_type="approval_request", approval_id=approval_id),
            InputRequestMessage(**ticket, message_type="input_request", input_request_id=input_id),
            TicketStatusChanged(**ticket, message_type="ticket_status_changed"),
        ],
    }
    for queue, bodies in messages.items():
        with queue_sessions.begin() as session:
            repo = PgmqRepository(session, config)
            sent = {repo.send(queue, body): body for body in bodies}
        with queue_sessions.begin() as session:
            repo = PgmqRepository(session, config)
            first = repo.read(queue)
            assert len(first) == config.batch_size
            last, = repo.read(queue)
            assert repo.read(queue) == []
            deliveries = [*first, last]
            assert {item.message_id: item.message for item in deliveries} == sent
            assert all(item.queue_name == queue and item.read_count == 1 for item in deliveries)
        with queue_sessions.begin() as session:
            repo = PgmqRepository(session, config)
            assert repo.delete(first[0])
            assert repo.archive(first[1])
            assert repo.delete(last)
        with queue_sessions.begin() as session:
            repo = PgmqRepository(session, config)
            assert repo.delete(first[0]) is False
            assert repo.archive(first[1]) is False


def test_caller_controls_send_read_and_acknowledgement_transactions(queue_sessions):
    config = MessagingConfig(visibility_timeout_seconds=37)
    queue = config.execution_queue
    message = TicketCreated(schema_version=1, message_type="ticket_created", ticket_id=uuid4())
    with queue_sessions() as producer:
        PgmqRepository(producer, config).send(queue, message)
        with queue_sessions.begin() as reader:
            assert PgmqRepository(reader, config).read(queue) == []
        producer.rollback()

    with queue_sessions.begin() as session:
        repo = PgmqRepository(session, config)
        assert repo.read(queue) == []
        message_id = repo.send(queue, message)
    with queue_sessions() as reader:
        delivery, = PgmqRepository(reader, config).read(queue)
        assert delivery.message_id == message_id
        with queue_sessions.begin() as other:
            assert PgmqRepository(other, config).read(queue) == []
        reader.rollback()

    with queue_sessions.begin() as session:
        delivery, = PgmqRepository(session, config).read(queue)
        assert delivery.read_count == 1
        assert delivery.visible_at >= delivery.enqueued_at + timedelta(seconds=config.visibility_timeout_seconds)
    with queue_sessions() as session:
        repo = PgmqRepository(session, config)
        assert repo.read(queue) == []
        assert repo.archive(delivery)
        session.rollback()
    with queue_sessions.begin() as session:
        # Expire visibility on this test row without sleeping or changing the read count.
        session.execute(text("UPDATE pgmq.q_ticket_execution SET vt = clock_timestamp() WHERE msg_id = :id"),
                        {"id": message_id})
        repeated, = PgmqRepository(session, config).read(queue)
        assert repeated.message_id == message_id and repeated.message == message
        assert repeated.read_count == 2
    with queue_sessions() as session:
        assert PgmqRepository(session, config).delete(repeated)
        session.rollback()
    with queue_sessions.begin() as session:
        assert PgmqRepository(session, config).delete(repeated)


def test_invalid_messages_are_isolated_and_can_be_archived(queue_sessions):
    config = MessagingConfig(batch_size=3)
    queue = config.events_queue
    wrong = TicketCreated(schema_version=1, message_type="ticket_created", ticket_id=uuid4())
    valid = TicketStatusChanged(schema_version=1, message_type="ticket_status_changed", ticket_id=uuid4())
    with queue_sessions.begin() as session:
        repo = PgmqRepository(session, config)
        with pytest.raises(ValidationError):
            repo.send(queue, wrong)
        with pytest.raises(ValueError, match="Unknown PGMQ queue"):
            repo.read("unrelated")
        assert repo.read(queue) == []
        # Simulate a producer bypassing the shared contract.
        invalid_ids = {
            session.scalar(text("SELECT pgmq.send(:queue, CAST(:body AS jsonb))"), {"queue": queue, "body": body})
            for body in ("{}", wrong.model_dump_json())
        }
        valid_id = repo.send(queue, valid)

    with queue_sessions.begin() as session:
        deliveries = PgmqRepository(session, config).read(queue)
        assert {item.message_id for item in deliveries if item.message is None} == invalid_ids
        assert [item.message for item in deliveries if item.message is not None] == [valid]
    with queue_sessions.begin() as session:
        repo = PgmqRepository(session, config)
        with pytest.raises(ValueError, match="Unknown PGMQ queue"):
            repo.delete(replace(deliveries[0], queue_name="unrelated"))
        with pytest.raises(ValueError, match="message ID"):
            repo.archive(replace(deliveries[0], message_id=True))
        for item in deliveries:
            if item.message is None:
                assert repo.archive(item)
            else:
                assert item.message_id == valid_id
                assert repo.delete(item)
        assert set(session.scalars(text("SELECT msg_id FROM pgmq.a_ticket_events"))) == invalid_ids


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
    config = MessagingConfig(**names)
    sessions = sessionmaker(fresh_postgres_engine)
    result = _setup(admin, **names)
    assert result.returncode == 0, result.stderr
    ticket = TicketCreated(schema_version=1, message_type="ticket_created", ticket_id=uuid4())
    event = TicketStatusChanged(schema_version=1, message_type="ticket_status_changed", ticket_id=ticket.ticket_id)
    with sessions.begin() as app:
        repo = PgmqRepository(app, config)
        pending = repo.send(config.execution_queue, ticket)
        archived = repo.send(config.events_queue, event)
        assert pending == archived  # Both queues start at the same ID.
    with sessions.begin() as app:
        repo = PgmqRepository(app, config)
        delivery, = repo.read(config.events_queue)
        assert delivery.message == event
        assert repo.archive(delivery)
    with admin.begin() as connection:
        connection.execute(text("REVOKE SELECT ON pgmq.q_custom_execution FROM neatjoy_app"))
        connection.execute(text("GRANT SELECT ON pgmq.a_custom_events TO neatjoy_app"))

    result = _setup(admin, **names)
    assert result.returncode == 0, result.stderr
    with sessions.begin() as app:
        repo = PgmqRepository(app, config)
        delivery, = repo.read(config.execution_queue)
        assert delivery.message_id == pending and delivery.message == ticket
        assert repo.delete(delivery)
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
