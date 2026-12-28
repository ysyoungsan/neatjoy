"""Polling behaviour without real sleeps, database connections or business effects."""
import logging
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import UUID, uuid4

import pytest

from backend_core.repositories.job_discovery import JobCandidate, JobDiscoveryPage
from config import WorkerConfig
from managers.job_flow_manager import JobAttemptCommitError, JobClaimRejected, JobFlowManager
from services.lease_renewal import LeaseRenewalError
from worker import Worker


def _candidate(*, resumed=False):
    return JobCandidate(
        ticket_id=uuid4(), job_id=uuid4(), expected_state_version=4 if resumed else 1,
        expected_previous_attempt_id=uuid4() if resumed else None,
        wait_response_id=uuid4() if resumed else None,
    )


@pytest.fixture
def polling():
    config = WorkerConfig(openai_api_key="", poll_interval_seconds=17, poll_batch_size=3)
    manager = Mock(spec=JobFlowManager)
    manager.discover_jobs.return_value = JobDiscoveryPage((), None)
    manager.run_job.return_value = SimpleNamespace(status="completed")
    return Worker(manager, config), manager


def test_polls_all_pages_and_forwards_exact_candidate_arguments(polling):
    worker, manager = polling
    first, resumed, last = _candidate(), _candidate(resumed=True), _candidate()
    a, b = UUID(int=1), UUID(int=2)
    manager.discover_jobs.side_effect = [
        JobDiscoveryPage((first,), a), JobDiscoveryPage((), b),
        JobDiscoveryPage((resumed, last), None), JobDiscoveryPage((), None),
    ]
    manager.run_job.side_effect = [SimpleNamespace(status=s) for s in ("waiting", "completed", "completed")]
    assert worker.poll_once()
    assert worker.poll_once()
    assert manager.discover_jobs.call_args_list == [
        call(limit=3, after_ticket_id=cursor) for cursor in (None, a, b, None)
    ]
    assert manager.run_job.call_args_list == [call(**c) for c in (first, resumed, last)]


def test_nonadvancing_cursor_cannot_spin(polling):
    worker, manager = polling
    manager.discover_jobs.return_value = JobDiscoveryPage((), uuid4())
    assert not worker.poll_once()
    assert manager.discover_jobs.call_count == 2


@pytest.mark.parametrize("failure", ["stale", "commit", "lease", "runtime", "failed", "recovery_required"])
def test_one_problem_does_not_retry_or_starve_another_job(polling, failure, caplog):
    worker, manager = polling
    a, b = _candidate(), _candidate()
    token, attempt = uuid4(), uuid4()
    manager.discover_jobs.return_value = JobDiscoveryPage((a, b), None)
    problem = {
        "stale": JobClaimRejected("private details"),
        "commit": JobAttemptCommitError("claim", attempt, token),
        "lease": LeaseRenewalError("private details"),
        "runtime": RuntimeError("private details"),
    }.get(failure, SimpleNamespace(status=failure))
    manager.run_job.side_effect = [problem, SimpleNamespace(status="completed")]
    with caplog.at_level(logging.INFO):
        assert worker.poll_once() is (failure == "stale")
    assert manager.run_job.call_args_list == [call(**a), call(**b)]
    assert str(a["job_id"]) in caplog.text
    assert "private details" not in caplog.text and str(token) not in caplog.text
    if failure == "commit":
        assert str(attempt) in caplog.text


def test_discovery_failure_and_idle_sweep_wait_before_starting_over(polling, monkeypatch, caplog):
    worker, manager = polling
    cursor = uuid4()
    manager.discover_jobs.side_effect = [
        JobDiscoveryPage((), cursor), RuntimeError("private details"), JobDiscoveryPage((), None),
    ]
    waits = []

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            worker.stop()

    monkeypatch.setattr(worker._stop, "wait", wait)
    worker.run()
    assert waits == [17, 17]
    assert manager.discover_jobs.call_args_list == [
        call(limit=3, after_ticket_id=value) for value in (None, cursor, None)
    ]
    manager.run_job.assert_not_called()
    assert "Job discovery failed" in caplog.text and "private details" not in caplog.text


def test_stop_wakes_idle_loop(polling):
    worker, manager = polling
    discovered = Event()

    def empty(**kwargs):
        discovered.set()
        return JobDiscoveryPage((), None)

    manager.discover_jobs.side_effect = empty
    thread = Thread(target=worker.run, daemon=True)
    thread.start()
    try:
        assert discovered.wait(3)
    finally:
        worker.stop()
        thread.join(3)
    assert not thread.is_alive()
    manager.discover_jobs.assert_called_once()
    manager.run_job.assert_not_called()


@pytest.mark.parametrize("when", ["before", "discovery", "job"])
def test_shutdown_stops_new_claims_and_pages(polling, when):
    worker, manager = polling
    first, second = _candidate(), _candidate()

    def discover(**kwargs):
        if when == "discovery":
            worker.stop()
        return JobDiscoveryPage((first, second), uuid4())

    def run(**kwargs):
        worker.stop()
        return SimpleNamespace(status="completed")

    manager.discover_jobs.side_effect = discover
    manager.run_job.side_effect = run
    if when == "before":
        worker.stop()
    worker.run()
    assert manager.discover_jobs.call_count == int(when != "before")
    assert manager.run_job.call_args_list == ([call(**first)] if when == "job" else [])


def test_process_interrupt_is_not_a_candidate_failure(polling):
    worker, manager = polling
    manager.discover_jobs.return_value = JobDiscoveryPage((_candidate(), _candidate()), None)
    manager.run_job.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        worker.poll_once()
    manager.run_job.assert_called_once()
