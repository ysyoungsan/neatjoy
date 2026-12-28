"""Worker-level recovery budget configuration; no database is needed."""

from dataclasses import FrozenInstanceError

import pytest

from config import RecoveryBudgetConfig, WorkerConfig


_SETTINGS = {
    "claim_max_retries": 3,
    "claim_retry_delay_seconds": 15,
    "reconciliation_max_attempts": 3,
    "reconciliation_delay_seconds": 30,
}


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in _SETTINGS:
        monkeypatch.delenv(f"WORKER_{name.upper()}", raising=False)
    for name in ("LEASE_DURATION", "RENEWAL_INTERVAL", "DATABASE_TIMEOUT", "LIFECYCLE_TIMEOUT"):
        monkeypatch.delenv(f"WORKER_{name}_SECONDS", raising=False)
    monkeypatch.delenv("WORKER_POLL_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("WORKER_POLL_BATCH_SIZE", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")


def test_default_recovery_budget_settings():
    config = RecoveryBudgetConfig()
    assert config == RecoveryBudgetConfig(**_SETTINGS)
    assert RecoveryBudgetConfig.from_env() == config
    worker = WorkerConfig.from_env()
    assert worker.recovery_budget == config
    assert worker.poll_interval_seconds == 30
    assert "test-key" not in repr(worker)


@pytest.mark.parametrize("name", _SETTINGS)
@pytest.mark.parametrize("value", [0, 9])
def test_config_accepts_nonnegative_integer_settings(name, value):
    config = RecoveryBudgetConfig(**{name: value})
    assert getattr(config, name) == value
    assert WorkerConfig(openai_api_key="test-key", recovery_budget=config).recovery_budget is config


@pytest.mark.parametrize("name", _SETTINGS)
@pytest.mark.parametrize("value", [-1, True, 1.5, "3", None])
def test_config_rejects_invalid_direct_settings(name, value):
    with pytest.raises(ValueError, match=name):
        RecoveryBudgetConfig(**{name: value})


@pytest.mark.parametrize("name", _SETTINGS)
@pytest.mark.parametrize("value", ["0", "7"])
def test_config_reads_environment_override(monkeypatch, name, value):
    monkeypatch.setenv(f"WORKER_{name.upper()}", value)
    worker = WorkerConfig.from_env()
    assert worker.recovery_budget == RecoveryBudgetConfig(**{name: int(value)})


@pytest.mark.parametrize("name", _SETTINGS)
@pytest.mark.parametrize("value", ["-1", "true", "1.5", "", "abc"])
def test_config_rejects_invalid_environment_setting(monkeypatch, name, value):
    env_name = f"WORKER_{name.upper()}"
    monkeypatch.setenv(env_name, value)
    with pytest.raises(ValueError, match=env_name):
        WorkerConfig.from_env()


def test_recovery_config_does_not_require_openai_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY")
    assert RecoveryBudgetConfig.from_env() == RecoveryBudgetConfig()
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY is required"):
        WorkerConfig.from_env()


def test_worker_poll_setting_still_loaded(monkeypatch):
    monkeypatch.setenv("WORKER_POLL_INTERVAL_SECONDS", "45")
    assert WorkerConfig.from_env().poll_interval_seconds == 45


def test_invalid_poll_interval_still_rejected(monkeypatch):
    monkeypatch.setenv("WORKER_POLL_INTERVAL_SECONDS", "0")
    with pytest.raises(ValueError, match="WORKER_POLL_INTERVAL_SECONDS must be positive"):
        WorkerConfig.from_env()


def test_budget_configuration_is_immutable():
    config = RecoveryBudgetConfig()
    with pytest.raises(FrozenInstanceError):
        config.claim_max_retries = 10
