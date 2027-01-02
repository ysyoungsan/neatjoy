"""Exercise the setup command and shared repository on disposable PostgreSQL."""
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Event
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.errors import InsufficientPrivilege
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker

from backend_core.config import MessagingConfig
from backend_core.notifications import PostgresListener
from backend_core.repositories.pgmq import PgmqRepository
from backend_core.schemas.queue_message import (
    ApprovalDecided, ApprovalRequest, InputRequestMessage, InputResponded, TicketCreated, TicketStatusChanged,
)

from .disposable_postgres import DISPOSABLE_QUEUE_TESTS


pytestmark = DISPOSABLE_QUEUE_TESTS


@pytest.fixture
def queue_config():
    return None  # These tests run the setup command themselves.


@pytest.fixture
def admin(fresh_postgres_engine):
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


@contextmanager
def _listening(engine, config, channel):
    listener = PostgresListener(engine, config, channel=channel)
    wake, stop = Event(), Event()
    with ThreadPoolExecutor(max_workers=1) as executor:
        task = executor.submit(listener.run, wake=wake, stop=stop)
        try:
            assert wake.wait(5), "The consumer must check the queue immediately after LISTEN"
            wake.clear()
            yield wake
        finally:
            stop.set()
            task.result(timeout=3)


def test_send_notifies_only_on_commit_and_keeps_the_payload_empty(queue_sessions, fresh_postgres_engine):
    config = MessagingConfig(batch_size=2)
    queue = config.execution_queue
    message = TicketCreated(schema_version=1, message_type="ticket_created", ticket_id=uuid4())
    url = fresh_postgres_engine.url.set(drivername="postgresql")
    with psycopg.connect(url.render_as_string(hide_password=False), autocommit=True) as observer:
        observer.execute(sql.SQL("LISTEN {}").format(sql.Identifier(config.ready_channel)))
        with queue_sessions() as session:
            repo = PgmqRepository(session, config)
            repo.send(queue, message)
            assert not list(observer.notifies(timeout=0.1))
            session.rollback()
            assert not list(observer.notifies(timeout=0.1))

            # Identical signals can be folded together. Both queue entries must survive.
            ids = {repo.send(queue, message) for _ in range(config.batch_size)}
            session.commit()
        notice, = observer.notifies(timeout=3, stop_after=1)
        assert notice.channel == config.ready_channel and notice.payload == ""
        with queue_sessions.begin() as session:
            deliveries = PgmqRepository(session, config).read(queue)
            assert len(deliveries) == 2
            assert {item.message_id for item in deliveries} == ids


@pytest.mark.parametrize("config", [
    MessagingConfig(),
    MessagingConfig(ready_channel="select", updated_channel="custom_updates"),
])
def test_each_listener_wakes_for_its_own_queue(queue_sessions, fresh_postgres_engine, config):
    ticket = {"schema_version": 1, "ticket_id": uuid4(), "approval_id": uuid4()}
    request = ApprovalRequest(**ticket, message_type="approval_request")
    decision = ApprovalDecided(**ticket, message_type="approval_decided")
    with (
        _listening(fresh_postgres_engine, config, config.ready_channel) as worker,
        _listening(fresh_postgres_engine, config, config.updated_channel) as flask,
    ):
        for queue, body, target, other in (
            (config.events_queue, request, flask, worker),
            (config.execution_queue, decision, worker, flask),
        ):
            with queue_sessions.begin() as session:
                PgmqRepository(session, config).send(queue, body)
            assert target.wait(3)
            target.clear()
            assert not other.is_set()
            with queue_sessions.begin() as session:
                delivery, = PgmqRepository(session, config).read(queue)
                assert delivery.message == body


def test_listener_reconnects_and_requests_a_queue_check_after_disconnect(queue_sessions, fresh_postgres_engine):
    url = fresh_postgres_engine.url.update_query_dict({"application_name": "test_listener"})
    config = MessagingConfig(listen_database_url=url.render_as_string(hide_password=False), reconnect_delay_seconds=1)
    queue = config.execution_queue
    message = TicketCreated(schema_version=1, message_type="ticket_created", ticket_id=uuid4())
    listener_pid = text("""
        SELECT pid FROM pg_stat_activity
        WHERE application_name = 'test_listener' AND usename = current_user AND xact_start IS NULL
    """)
    with _listening(fresh_postgres_engine, config, config.ready_channel) as wake:
        with queue_sessions.begin() as session:
            pid = session.execute(listener_pid).scalar_one()
            assert session.scalar(text("SELECT pg_terminate_backend(:pid, 2000)"), {"pid": pid})
            PgmqRepository(session, config).send(queue, message)

        assert wake.wait(5)
        wake.clear()
        with queue_sessions.begin() as session:
            assert session.execute(listener_pid).scalar_one() != pid
            repo = PgmqRepository(session, config)
            delivery, = repo.read(queue)
            assert delivery.message == message
            repo.send(queue, message)
        assert wake.wait(3), "The new connection must subscribe again"

    with queue_sessions.begin() as session:
        assert session.scalar(listener_pid) is None


def test_setup_creates_durable_queues_and_allows_message_delivery(admin, queue_sessions):
    with admin.connect() as connection:
        tables = connection.execute(text("""
            SELECT relname, relpersistence FROM pg_class
            WHERE relnamespace = 'pgmq'::regnamespace AND relkind = 'r' AND relname <> 'meta'
        """)).all()
        assert {row.relname: row.relpersistence for row in tables} == {
            "q_pgmq_to_worker": "p", "a_pgmq_to_worker": "p",
            "q_pgmq_to_api": "p", "a_pgmq_to_api": "p",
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
        session.execute(text("UPDATE pgmq.q_pgmq_to_worker SET vt = clock_timestamp() WHERE msg_id = :id"),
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
        assert set(session.scalars(text("SELECT msg_id FROM pgmq.a_pgmq_to_api"))) == invalid_ids


def test_setup_limits_access_to_the_selected_queues(admin, fresh_postgres_engine):
    with admin.begin() as connection:
        connection.execute(text("CREATE EXTENSION pgmq"))
        connection.execute(text("SELECT pgmq.create('unrelated')"))
        connection.execute(text("SELECT pgmq.create('pgmq_to_api')"))
        connection.execute(text("GRANT SELECT ON pgmq.q_unrelated TO neatjoy_migrator"))
        connection.execute(text("GRANT SELECT ON pgmq.q_pgmq_to_api TO PUBLIC"))
        connection.execute(text("GRANT SELECT ON pgmq.a_pgmq_to_api TO authenticated"))
    result = _setup(admin)
    assert result.returncode == 0, result.stderr
    with fresh_postgres_engine.connect() as app:
        assert app.scalar(text("SELECT has_table_privilege('neatjoy_migrator', 'pgmq.q_unrelated', 'SELECT')"))
        for role in ("anon", "authenticated", "service_role", "neatjoy_migrator"):
            assert not app.scalar(text("""
                SELECT has_schema_privilege(:role, 'pgmq', 'USAGE')
                    OR has_table_privilege(:role, 'pgmq.q_pgmq_to_api', 'SELECT')
                    OR has_table_privilege(:role, 'pgmq.a_pgmq_to_api', 'SELECT')
            """), {"role": role})
        for statement in (
            "SELECT pgmq.create('forbidden')",
            "SELECT pgmq.drop_queue('pgmq_to_worker')",
            "SELECT pgmq.purge_queue('pgmq_to_api')",
            "SELECT * FROM pgmq.meta",
            "SELECT pgmq.send('unrelated', '{}'::jsonb)",
            "SELECT * FROM pgmq.read('unrelated', 30, 1)",
            "UPDATE pgmq.q_pgmq_to_worker SET message = '{}'::jsonb",
            "SELECT message FROM pgmq.a_pgmq_to_api",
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


def test_switching_to_new_defaults_preserves_existing_queues(admin, fresh_postgres_engine):
    previous = MessagingConfig(execution_queue="ticket_execution", events_queue="ticket_events")
    result = _setup(admin, PGMQ_EXECUTION_QUEUE=previous.execution_queue, PGMQ_EVENTS_QUEUE=previous.events_queue)
    assert result.returncode == 0, result.stderr
    sessions = sessionmaker(fresh_postgres_engine)
    ticket = TicketCreated(schema_version=1, message_type="ticket_created", ticket_id=uuid4())
    event = TicketStatusChanged(schema_version=1, message_type="ticket_status_changed", ticket_id=ticket.ticket_id)
    with sessions.begin() as session:
        repo = PgmqRepository(session, previous)
        repo.send(previous.execution_queue, ticket)
        repo.send(previous.events_queue, event)

    result = _setup(admin)
    assert result.returncode == 0, result.stderr
    current = MessagingConfig()
    with sessions.begin() as session:
        repo = PgmqRepository(session, current)
        assert repo.read(current.execution_queue) == []
        assert repo.read(current.events_queue) == []
        old = PgmqRepository(session, previous)
        work, = old.read(previous.execution_queue)
        update, = old.read(previous.events_queue)
        assert work.message == ticket and update.message == event


def test_incompatible_queue_rolls_back_setup_without_replacing_it(admin):
    with admin.begin() as connection:
        connection.execute(text("CREATE EXTENSION pgmq"))
        connection.execute(text("SELECT pgmq.create_unlogged('pgmq_to_api')"))
        pending = connection.scalar(text("SELECT pgmq.send('pgmq_to_api', '{}'::jsonb)"))

    result = _setup(admin)
    assert result.returncode == 1
    assert "pgmq_to_api" in result.stderr and "Traceback" not in result.stderr
    with admin.connect() as connection:
        assert connection.scalars(text("SELECT queue_name FROM pgmq.meta")).all() == ["pgmq_to_api"]
        assert connection.scalar(text("SELECT msg_id FROM pgmq.q_pgmq_to_api")) == pending
        assert not connection.scalar(text("SELECT has_schema_privilege('neatjoy_app', 'pgmq', 'USAGE')"))
