"""Worker configuration and process lifecycle."""
import os
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from backend_core.config import DEFAULT_MESSAGING, MessagingConfig
from config import WorkerConfig
from handlers import registration
from handlers.registry import HandlerRegistry
from services import input_registration


_DEFAULTS = {
    "poll_interval_seconds": 30,
    "poll_batch_size": 50,
    "lease_duration_seconds": 60,
    "renewal_interval_seconds": 15,
    "database_timeout_seconds": 5,
    "lifecycle_timeout_seconds": 10,
}


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for field in MessagingConfig.model_fields.values():
        monkeypatch.delenv(field.alias, raising=False)
    for name in list(os.environ):
        if name.startswith("WORKER_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")


def test_default_worker_settings():
    worker = WorkerConfig.from_env()
    assert worker == WorkerConfig(openai_api_key="test-key", **_DEFAULTS)


def test_worker_reads_messaging_settings_once(monkeypatch):
    monkeypatch.setenv("PGMQ_EXECUTION_QUEUE", "custom_execution")
    monkeypatch.setenv("TICKET_READY_CHANNEL", "custom_ready")
    monkeypatch.setenv("PGMQ_VISIBILITY_TIMEOUT_SECONDS", "90")
    worker = WorkerConfig.from_env()
    monkeypatch.setenv("PGMQ_EXECUTION_QUEUE", "changed")
    assert worker.messaging == MessagingConfig(
        execution_queue="custom_execution", ready_channel="custom_ready", visibility_timeout_seconds=90,
    )
    assert worker.lease_duration_seconds == 60


def test_worker_reads_all_setting_overrides_once(monkeypatch):
    overrides = dict(poll_interval_seconds=10, poll_batch_size=7,
                     lease_duration_seconds=75, renewal_interval_seconds=13,
                     database_timeout_seconds=7, lifecycle_timeout_seconds=4)
    for name, value in overrides.items():
        monkeypatch.setenv(f"WORKER_{name.upper()}", str(value))
    worker = WorkerConfig.from_env()
    monkeypatch.setenv("WORKER_LEASE_DURATION_SECONDS", "120")
    assert worker == WorkerConfig(openai_api_key="test-key", **overrides)
    assert "test-key" not in repr(worker)


@pytest.mark.parametrize("name", _DEFAULTS)
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "15", None])
def test_invalid_direct_setting(name, value):
    with pytest.raises(ValueError, match=f"WORKER_{name.upper()}"):
        WorkerConfig(openai_api_key="test-key", **{name: value})


@pytest.mark.parametrize("name", _DEFAULTS)
@pytest.mark.parametrize("value", ["0", "-1", "true", "1.5", "", "abc"])
def test_invalid_environment_setting(monkeypatch, name, value):
    variable = f"WORKER_{name.upper()}"
    monkeypatch.setenv(variable, value)
    with pytest.raises(ValueError, match=variable):
        WorkerConfig.from_env()


@pytest.mark.parametrize("interval,timeout,duration", [(15, 5, 20), (15, 5, 19), (60, 1, 60)])
def test_requires_renewal_margin(interval, timeout, duration):
    with pytest.raises(ValueError, match="WORKER_LEASE_DURATION_SECONDS must exceed"):
        WorkerConfig(openai_api_key="", lease_duration_seconds=duration,
                     renewal_interval_seconds=interval, database_timeout_seconds=timeout)


def test_one_second_margin_is_valid(monkeypatch):
    monkeypatch.setenv("WORKER_LEASE_DURATION_SECONDS", "21")
    assert WorkerConfig.from_env().lease_duration_seconds == 21


@pytest.mark.parametrize("overrides,invalid", [
    ({}, None),
    ({"WORKER_LEASE_DURATION_SECONDS": "75"}, None),
    ({"WORKER_POLL_BATCH_SIZE": "0"}, "WORKER_POLL_BATCH_SIZE"),
    ({"WORKER_LEASE_DURATION_SECONDS": "20"}, "WORKER_LEASE_DURATION_SECONDS"),
    ({"WORKER_RENEWAL_INTERVAL_SECONDS": "55"}, "WORKER_RENEWAL_INTERVAL_SECONDS"),
    ({"WORKER_DATABASE_TIMEOUT_SECONDS": "0"}, "WORKER_DATABASE_TIMEOUT_SECONDS"),
    ({"WORKER_LIFECYCLE_TIMEOUT_SECONDS": "bad-value"}, "WORKER_LIFECYCLE_TIMEOUT_SECONDS"),
    ({"PGMQ_EXECUTION_QUEUE": "pgmq_to_api"}, "PGMQ_EXECUTION_QUEUE"),
    ({"TICKET_UPDATED_CHANNEL": DEFAULT_MESSAGING.ready_channel}, "TICKET_UPDATED_CHANNEL"),
    ({"LISTEN_DATABASE_URL": "bad-value"}, "LISTEN_DATABASE_URL"),
    ({"PGMQ_BATCH_SIZE": "0"}, "PGMQ_BATCH_SIZE"),
])
def test_worker_entry_point(monkeypatch, overrides, invalid):
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    process = subprocess.run(
        [sys.executable, "-B", "-m", "src.app", "--check-config"],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, **overrides}, capture_output=True, text=True, timeout=15,
    )
    if invalid:
        assert process.returncode == 1
        assert invalid in process.stderr
        assert "bad-value" not in process.stderr and "Traceback" not in process.stderr
    else:
        assert process.returncode == 0, process.stderr
        assert "Worker configuration validated." in process.stdout


@pytest.fixture
def entry_point(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from src import app

    return app


@pytest.mark.parametrize("value", ["", "invalid-private-url"])
def test_polling_rejects_invalid_database_url_without_logging_it(entry_point, monkeypatch, value, caplog):
    if value:
        monkeypatch.setenv("DATABASE_URL", value)
    assert entry_point.main(["--once"]) == 1
    assert "DATABASE_URL" in caplog.text and "invalid-private-url" not in caplog.text


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_continuous_worker_handles_stop_and_releases_resources(entry_point, monkeypatch, signum):
    engine, worker = Mock(), Mock()
    previous = {key: signal.getsignal(key) for key in (signal.SIGINT, signal.SIGTERM)}
    monkeypatch.setattr("backend_core.database.Database.create_engine", Mock(return_value=engine))
    monkeypatch.setattr(entry_point.WorkerFactory, "build", Mock(return_value=worker))

    def interrupt():
        handler = signal.getsignal(signum)
        assert handler is not previous[signum]
        handler(signum, None)

    worker.run.side_effect = interrupt
    assert entry_point.main([]) == 0
    worker.run.assert_called_once_with()
    worker.stop.assert_called_once_with()
    worker.poll_once.assert_not_called()
    engine.dispose.assert_called_once_with()
    assert all(signal.getsignal(key) == old for key, old in previous.items())


def test_once_reports_an_unsuccessful_sweep_and_disposes_engine(entry_point, monkeypatch):
    engine, worker = Mock(), Mock()
    monkeypatch.setattr("backend_core.database.Database.create_engine", Mock(return_value=engine))
    monkeypatch.setattr(entry_point.WorkerFactory, "build", Mock(return_value=worker))
    worker.poll_once.return_value = False
    assert entry_point.main(["--once"]) == 1
    worker.poll_once.assert_called_once_with()
    worker.run.assert_not_called()
    engine.dispose.assert_called_once_with()


@pytest.mark.parametrize("args,method", [([], "run"), (["--once"], "poll_once")])
def test_startup_builds_central_registry_once(entry_point, monkeypatch, caplog, args, method):
    monkeypatch.setenv("PGMQ_EVENTS_QUEUE", "custom_events")
    engine = Mock()
    monkeypatch.setattr("backend_core.database.Database.create_engine", Mock(return_value=engine))
    entries = Mock(return_value=(dict(key="validate_request", handler=Mock()),))
    monkeypatch.setattr(registration.HandlerRegistryFactory, "registrations", entries)
    factory = Mock(wraps=registration.HandlerRegistryFactory)
    monkeypatch.setattr(registration, "HandlerRegistryFactory", factory)
    inputs = Mock(wraps=input_registration.InputResolverFactory)
    monkeypatch.setattr(input_registration, "InputResolverFactory", inputs)
    poll = Mock(return_value=True)
    monkeypatch.setattr(f"worker.Worker.{method}", poll)

    assert entry_point.main(args) == 0
    inputs.assert_called_once()
    sessions = inputs.call_args.args[0]
    factory.assert_called_once_with(sessions, messaging=MessagingConfig(events_queue="custom_events"))
    entries.assert_called_once_with()
    poll.assert_called_once_with()
    assert "No business handlers registered" not in caplog.text
    engine.dispose.assert_called_once_with()


def test_explicit_empty_registry_bypasses_central_registration(entry_point, monkeypatch, caplog):
    factory = Mock()
    monkeypatch.setattr(registration, "HandlerRegistryFactory", factory)
    entry_point.WorkerFactory(Mock(), WorkerConfig(openai_api_key=""), handlers=HandlerRegistry()).build()
    factory.assert_not_called()
    assert "No business handlers registered" in caplog.text
