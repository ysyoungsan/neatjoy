"""Worker lease timings are validated before the first claim."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from config import WorkerConfig


_DEFAULTS = {
    "lease_duration_seconds": 60,
    "renewal_interval_seconds": 15,
    "database_timeout_seconds": 5,
    "lifecycle_timeout_seconds": 10,
}


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in list(os.environ):
        if name.startswith("WORKER_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")


def test_default_worker_timings():
    worker = WorkerConfig.from_env()
    assert worker == WorkerConfig(openai_api_key="test-key", **_DEFAULTS)


def test_worker_reads_all_timing_overrides_once(monkeypatch):
    overrides = dict(lease_duration_seconds=75, renewal_interval_seconds=13,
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
    ({"WORKER_LEASE_DURATION_SECONDS": "20"}, "WORKER_LEASE_DURATION_SECONDS"),
    ({"WORKER_RENEWAL_INTERVAL_SECONDS": "55"}, "WORKER_RENEWAL_INTERVAL_SECONDS"),
    ({"WORKER_DATABASE_TIMEOUT_SECONDS": "0"}, "WORKER_DATABASE_TIMEOUT_SECONDS"),
    ({"WORKER_LIFECYCLE_TIMEOUT_SECONDS": "bad-value"}, "WORKER_LIFECYCLE_TIMEOUT_SECONDS"),
])
def test_worker_entry_point(monkeypatch, overrides, invalid):
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    process = subprocess.run(
        [sys.executable, "-B", "-m", "src.app"],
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
