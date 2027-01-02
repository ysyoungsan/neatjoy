"""Shared Flask and Worker settings, independent of a running database."""

import pytest
from pydantic import ValidationError

from backend_core.config import MessagingConfig


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for field in MessagingConfig.model_fields.values():
        monkeypatch.delenv(field.alias, raising=False)


def test_default_settings():
    config = MessagingConfig.from_env()
    assert config.execution_queue == "ticket_execution"
    assert config.events_queue == "ticket_events"
    assert config.ready_channel == "ticket_ready"
    assert config.updated_channel == "ticket_updated"
    assert config.batch_size == 1
    assert config.visibility_timeout_seconds == 60
    assert config.reconnect_delay_seconds == 5
    assert config.listen_database_url is None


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
    ("PGMQ_EXECUTION_QUEUE", "ticket_events"),
    ("PGMQ_EVENTS_QUEUE", "x" * 48),
    ("PGMQ_EXECUTION_QUEUE", "invalid name"),
    ("PGMQ_EVENTS_QUEUE", "MixedCase"),
    ("TICKET_UPDATED_CHANNEL", "ticket_ready"),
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
