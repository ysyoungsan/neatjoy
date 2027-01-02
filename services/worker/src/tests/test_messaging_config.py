"""Shared Flask and Worker settings, independent of a running database."""

from threading import Event
from unittest.mock import Mock

import psycopg
import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine

from backend_core.config import DEFAULT_MESSAGING, MessagingConfig
from backend_core.notifications import PostgresListener


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for field in MessagingConfig.model_fields.values():
        monkeypatch.delenv(field.alias, raising=False)


def test_default_settings():
    config = MessagingConfig.from_env()
    assert config.execution_queue == "pgmq_to_worker"
    assert config.events_queue == "pgmq_to_api"
    assert config.ready_channel == "notify_to_worker"
    assert config.updated_channel == "notify_to_api"
    assert config.batch_size == 1
    assert config.visibility_timeout_seconds == 60
    assert config.reconnect_delay_seconds == 5
    assert config.listen_database_url is None


def test_listener_rejects_an_unconfigured_channel():
    engine = create_engine("postgresql+psycopg://localhost/postgres")
    with pytest.raises(ValueError, match="channel"):
        PostgresListener(engine, MessagingConfig(), channel="unrelated")


def test_listener_retries_without_logging_credentials_and_stops_during_backoff(monkeypatch, caplog):
    config = MessagingConfig(reconnect_delay_seconds=19)
    engine = create_engine("postgresql+psycopg://app:private-password@db/postgres")
    listener = PostgresListener(engine, config, channel=config.updated_channel)
    connect = Mock(side_effect=psycopg.OperationalError("private-password"))
    monkeypatch.setattr(psycopg, "connect", connect)
    wake, stop = Event(), Event()
    wait = Mock(side_effect=lambda seconds: stop.set())
    monkeypatch.setattr(stop, "wait", wait)

    listener.run(wake=wake, stop=stop)

    connect.assert_called_once()
    wait.assert_called_once_with(config.reconnect_delay_seconds)
    assert not wake.is_set()
    assert "OperationalError" in caplog.text and "private-password" not in caplog.text


def test_overrides_are_immutable_and_keep_credentials_private(monkeypatch):
    url = "postgresql+psycopg://app:private-password@db:5432/postgres"
    settings = {
        "PGMQ_EXECUTION_QUEUE": "x" * 47,
        "PGMQ_EVENTS_QUEUE": "events_2",
        "TICKET_READY_CHANNEL": "y" * 63,
        "TICKET_UPDATED_CHANNEL": "updated_2",
        "PGMQ_BATCH_SIZE": "4",
        "PGMQ_VISIBILITY_TIMEOUT_SECONDS": "45",
        "LISTEN_RECONNECT_DELAY_SECONDS": "3",
        "LISTEN_DATABASE_URL": url,
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)

    config = MessagingConfig.from_env()
    assert config.execution_queue == settings["PGMQ_EXECUTION_QUEUE"]
    assert config.events_queue == "events_2"
    assert config.ready_channel == settings["TICKET_READY_CHANNEL"]
    assert config.updated_channel == "updated_2"
    assert config.batch_size == 4
    assert config.visibility_timeout_seconds == 45
    assert config.reconnect_delay_seconds == 3
    assert config.listen_database_url.get_secret_value() == url
    assert "private-password" not in repr(config)
    with pytest.raises(ValidationError):
        config.batch_size = 5


@pytest.mark.parametrize("name, value", [
    ("PGMQ_EXECUTION_QUEUE", "pgmq_to_api"),
    ("PGMQ_EVENTS_QUEUE", "x" * 48),
    ("PGMQ_EXECUTION_QUEUE", "invalid name"),
    ("PGMQ_EVENTS_QUEUE", "MixedCase"),
    ("TICKET_UPDATED_CHANNEL", DEFAULT_MESSAGING.ready_channel),
    ("TICKET_READY_CHANNEL", "x" * 64),
    ("TICKET_READY_CHANNEL", "1channel"),
    ("TICKET_UPDATED_CHANNEL", "channel;"),
    ("TICKET_UPDATED_CHANNEL", ""),
    ("LISTEN_DATABASE_URL", "postgresql://user:private-password@db/postgres"),
    ("LISTEN_DATABASE_URL", "postgresql+psycopg://user:private-password@db:bad/postgres"),
])
def test_invalid_settings_report_the_variable_only(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError, match=name) as error:
        MessagingConfig.from_env()
    assert "private-password" not in str(error.value)


@pytest.mark.parametrize("name", [
    "PGMQ_BATCH_SIZE", "PGMQ_VISIBILITY_TIMEOUT_SECONDS", "LISTEN_RECONNECT_DELAY_SECONDS",
])
@pytest.mark.parametrize("value", ["", "0", "-1", "1.0", "true", "2147483648"])
def test_numeric_settings_require_positive_integers(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError, match=name):
        MessagingConfig.from_env()
