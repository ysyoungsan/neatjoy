import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from agents import Agent, Runner
from openai.types.responses import Response, ResponseOutputMessage, ResponseOutputText
from pydantic import ValidationError

from backend_core.schemas.conversation import JoyReply, MessageResult, PendingTurn
from src.agents.joy import JoyAgent
from src.app import create_app
from src.clients.joy_client import JoyClient
from src.config import JoyConfig
from src.services.joy_service import JoyService


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for name in (
        "DATABASE_URL", "SUPABASE_URL", "SUPABASE_ANON_KEY", "SUPABASE_JWT_ISSUER",
        "OPENAI_API_KEY", "JOY_MODEL", "JOY_HISTORY_LIMIT", "JOY_BOOKING_HISTORY_PAGE_SIZE", "JOY_TIMEOUT_SECONDS",
        "JOY_MAX_OUTPUT_TOKENS", "JOY_MAX_TURNS", "JOY_MAX_RETRIES",
        "JOY_TRACING_DISABLED", "JOY_TRACE_INCLUDE_SENSITIVE_DATA", "JOY_STORE",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-joy-key")
    monkeypatch.setenv("JOY_MODEL", "test-model")


def test_api_runs_without_joy():
    app = create_app()
    assert "joy_client" not in app.extensions
    assert "joy_agent" not in app.extensions
    assert "joy_service" not in app.extensions
    assert app.test_client().get("/health").status_code == 200


def test_joy_service_requires_both_database_and_joy_settings(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://localhost/postgres")
    assert "joy_service" not in create_app().extensions
    monkeypatch.setenv("OPENAI_API_KEY", "test-joy-key")
    monkeypatch.setenv("JOY_MODEL", "test-model")
    assert isinstance(create_app().extensions["joy_service"], JoyService)


@pytest.mark.parametrize("missing", ["OPENAI_API_KEY", "JOY_MODEL"])
def test_partial_configuration_fails_at_startup(configured, monkeypatch, missing):
    monkeypatch.setenv(missing, " ")
    with pytest.raises(ValueError, match="OPENAI_API_KEY and JOY_MODEL") as error:
        create_app()
    assert "test-joy-key" not in str(error.value)


@pytest.mark.parametrize("setting, value", [
    ("JOY_MODEL", "invalid model"),
    ("JOY_HISTORY_LIMIT", "0"),
    ("JOY_BOOKING_HISTORY_PAGE_SIZE", "0"),
    ("JOY_BOOKING_HISTORY_PAGE_SIZE", "101"),
    ("JOY_TIMEOUT_SECONDS", "-1"),
    ("JOY_MAX_OUTPUT_TOKENS", "many"),
    ("JOY_MAX_TURNS", "1.5"),
    ("JOY_MAX_TURNS", "1"),
    ("JOY_MAX_RETRIES", "-1"),
    ("JOY_MAX_RETRIES", "1.5"),
    ("JOY_TRACING_DISABLED", "maybe"),
    ("JOY_TRACE_INCLUDE_SENSITIVE_DATA", ""),
    ("JOY_STORE", "2"),
])
def test_invalid_settings_fail_at_startup(configured, monkeypatch, setting, value):
    monkeypatch.setenv(setting, value)
    with pytest.raises(ValidationError) as error:
        create_app()
    assert "test-joy-key" not in str(error.value)


def test_settings_are_private_and_local_to_each_app(configured, monkeypatch):
    with patch("src.clients.joy_client.AsyncOpenAI") as provider:
        app = create_app()
        monkeypatch.setenv("JOY_MODEL", "another-model")
        monkeypatch.setenv("JOY_BOOKING_HISTORY_PAGE_SIZE", "3")
        other = create_app()
        provider.assert_not_called()

    client = app.extensions["joy_client"]
    assert isinstance(client, JoyClient)
    assert isinstance(app.extensions["joy_agent"], JoyAgent)
    assert "joy_service" not in app.extensions
    assert app.extensions["joy_agent"] is not other.extensions["joy_agent"]
    assert client.config.model == "test-model"
    assert other.extensions["joy_client"].config.model == "another-model"
    assert client.config.history_limit == 20
    assert client.config.booking_history_page_size == 5
    assert other.extensions["joy_client"].config.booking_history_page_size == 3
    assert client.config.timeout_seconds == 30
    assert client.config.max_output_tokens == 1024
    assert client.config.max_turns == 8
    assert client.config.max_retries == 0
    assert client.config.tracing_disabled is True
    assert client.config.trace_include_sensitive_data is False
    assert client.config.store is False
    assert "test-joy-key" not in repr(client.config)
    assert "test-joy-key" not in client.config.model_dump_json()
    assert "test-joy-key" not in repr(app.config)


def test_run_uses_configured_sdk_without_tracing_or_response_storage(configured, monkeypatch):
    monkeypatch.setenv("JOY_HISTORY_LIMIT", "8")
    monkeypatch.setenv("JOY_TIMEOUT_SECONDS", "12")
    monkeypatch.setenv("JOY_MAX_OUTPUT_TOKENS", "256")
    monkeypatch.setenv("JOY_MAX_TURNS", "2")
    app = create_app()
    assert app.extensions["joy_client"].config.history_limit == 8

    # Exercise the real SDK runner and model adapter with a local provider response.
    question = MessageResult(
        id=uuid4(), conversation_id=uuid4(), sequence_no=1, role="customer",
        content_json={"blocks": [{"type": "text", "text": "Hi"}]},
        client_message_key="first", reply_to_message_id=None, created_at=datetime.now(UTC),
    )
    turn = PendingTurn(history=[question])
    expected = JoyReply(text="Hello", action="none")
    answer = ResponseOutputMessage(
        id="msg_test", role="assistant", type="message", status="completed",
        content=[ResponseOutputText(type="output_text", text=expected.model_dump_json(), annotations=[])],
    )
    response = Response.model_construct(id="resp_test", status="completed", output=[answer])
    with (
        patch("src.clients.joy_client.AsyncOpenAI") as provider,
        patch.object(Runner, "run", wraps=Runner.run) as run,
    ):
        api = provider.return_value.__aenter__.return_value
        api.responses.create = AsyncMock(return_value=response)
        result = asyncio.run(app.extensions["joy_agent"].reply(turn, is_guest=True))

    assert result == expected
    provider.assert_called_once_with(api_key="test-joy-key", timeout=12, max_retries=0)
    provider.return_value.__aexit__.assert_awaited_once()
    assert run.await_args.kwargs["max_turns"] == 2
    settings = run.await_args.kwargs["run_config"]
    assert settings.tracing_disabled and not settings.trace_include_sensitive_data
    assert settings.model_settings.parallel_tool_calls is False
    api.responses.create.assert_awaited_once()
    request = api.responses.create.await_args.kwargs
    assert request["text"]["format"]["type"] == "json_schema"
    assert "current visitor is a guest" in request["instructions"]
    assert request["model"] == "test-model"
    assert request["max_output_tokens"] == 256
    assert request["store"] is False


def test_sdk_overrides_are_applied_without_exporting_traces(configured, monkeypatch):
    monkeypatch.setenv("JOY_MAX_RETRIES", "2")
    monkeypatch.setenv("JOY_TRACING_DISABLED", "false")
    monkeypatch.setenv("JOY_TRACE_INCLUDE_SENSITIVE_DATA", "true")
    monkeypatch.setenv("JOY_STORE", "true")
    client = create_app().extensions["joy_client"]

    # Inspect the settings before the runner can send any trace or model data.
    with patch("src.clients.joy_client.AsyncOpenAI") as provider, patch.object(Runner, "run") as run:
        asyncio.run(client.run(Agent(name="Test"), [{"role": "user", "content": "Hi"}]))

    assert provider.call_args.kwargs["max_retries"] == 2
    settings = run.await_args.kwargs["run_config"]
    assert settings.tracing_disabled is False
    assert settings.trace_include_sensitive_data is True
    assert settings.model_settings.store is True


def test_timeout_closes_the_client_without_retrying(configured):
    client = JoyClient(JoyConfig.from_env())
    with patch("src.clients.joy_client.AsyncOpenAI") as provider:
        api = provider.return_value.__aenter__.return_value
        api.responses.create = AsyncMock(side_effect=TimeoutError)
        with pytest.raises(TimeoutError):
            asyncio.run(client.run(Agent(name="Test"), [{"role": "user", "content": "Hi"}]))
        api.responses.create.assert_awaited_once()
        provider.return_value.__aexit__.assert_awaited_once()
