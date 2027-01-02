"""Flask loads the shared messaging settings once per application."""

from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from backend_core.config import DEFAULT_MESSAGING, MessagingConfig
from src.app import create_app, run_api
from src.config import TicketEventConfig
from src.services.ticket_event_service import TicketEventService
from src.services.ticket_events import TicketEventConsumer


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for config in (MessagingConfig, TicketEventConfig):
        for field in config.model_fields.values():
            monkeypatch.delenv(field.alias, raising=False)
    for name in ("DATABASE_URL", "OPENAI_API_KEY", "JOY_MODEL"):
        monkeypatch.delenv(name, raising=False)


def test_messaging_settings_are_local_to_each_app(monkeypatch):
    first = create_app()
    monkeypatch.setenv("PGMQ_EVENTS_QUEUE", "custom_events")
    monkeypatch.setenv("TICKET_UPDATED_CHANNEL", "custom_updates")
    second = create_app()

    assert first.config["MESSAGING"] == MessagingConfig()
    assert second.config["MESSAGING"] == MessagingConfig(
        events_queue="custom_events", updated_channel="custom_updates",
    )
    assert "database_engine" not in second.extensions
    assert "ticket_events" not in second.extensions
    assert "ticket_event_service" not in second.extensions


def test_sse_settings(monkeypatch):
    config = TicketEventConfig.from_env()
    assert (config.heartbeat_seconds, config.connection_timeout_seconds, config.queue_size) == (15, 300, 50)
    monkeypatch.setenv("SSE_HEARTBEAT_SECONDS", "3")
    monkeypatch.setenv("SSE_CONNECTION_TIMEOUT_SECONDS", "90")
    monkeypatch.setenv("SSE_QUEUE_SIZE", "12")
    config = TicketEventConfig.from_env()
    assert (config.heartbeat_seconds, config.connection_timeout_seconds, config.queue_size) == (3, 90, 12)


@pytest.mark.parametrize("name, value", [
    ("PGMQ_EVENTS_QUEUE", "pgmq_to_worker"),
    ("TICKET_READY_CHANNEL", DEFAULT_MESSAGING.updated_channel),
    ("LISTEN_RECONNECT_DELAY_SECONDS", "0"),
    ("LISTEN_DATABASE_URL", "invalid-private-url"),
    ("API_EVENT_POLL_INTERVAL_SECONDS", "0"),
    ("API_EVENT_DATABASE_TIMEOUT_SECONDS", "-1"),
    ("SSE_HEARTBEAT_SECONDS", "0"),
    ("SSE_HEARTBEAT_SECONDS", "300"),
    ("SSE_CONNECTION_TIMEOUT_SECONDS", "12"),
    ("SSE_CONNECTION_TIMEOUT_SECONDS", "invalid"),
    ("SSE_QUEUE_SIZE", "-1"),
    ("SSE_QUEUE_SIZE", "0"),
    ("SSE_QUEUE_SIZE", str(2**64)),
])
def test_invalid_messaging_settings_stop_startup(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name) as error:
        create_app()
    assert "invalid-private-url" not in str(error.value)


def test_only_the_serving_process_starts_the_consumer(monkeypatch):
    calls = []

    @contextmanager
    def running(consumer):
        calls.append("start")
        try:
            yield
        finally:
            calls.append("stop")

    monkeypatch.setattr(TicketEventConsumer, "running", running)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/test")
    monkeypatch.setenv("API_EVENT_POLL_INTERVAL_SECONDS", "9")
    monkeypatch.setenv("API_EVENT_DATABASE_TIMEOUT_SECONDS", "3")
    app = create_app()
    assert isinstance(app.extensions["ticket_events"], TicketEventConsumer)
    assert isinstance(app.extensions["ticket_event_service"], TicketEventService)
    config = TicketEventConfig.from_env()
    assert (config.poll_interval_seconds, config.database_timeout_seconds) == (9, 3)
    assert calls == []
    server = Mock(side_effect=RuntimeError("server stopped"))
    monkeypatch.setattr(app, "run", server)
    with pytest.raises(RuntimeError, match="server stopped"):
        run_api(app)
    assert server.call_args.kwargs["use_reloader"] is False
    assert calls == ["start", "stop"]
