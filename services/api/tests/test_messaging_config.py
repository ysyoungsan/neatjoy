"""Flask loads the shared messaging settings once per application."""

import pytest

from backend_core.config import MessagingConfig
from src.app import create_app


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for field in MessagingConfig.model_fields.values():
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


@pytest.mark.parametrize("name, value", [
    ("PGMQ_EVENTS_QUEUE", "ticket_execution"),
    ("TICKET_READY_CHANNEL", "ticket_updated"),
    ("LISTEN_RECONNECT_DELAY_SECONDS", "0"),
    ("LISTEN_DATABASE_URL", "invalid-private-url"),
])
def test_invalid_messaging_settings_stop_startup(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name) as error:
        create_app()
    assert "invalid-private-url" not in str(error.value)
