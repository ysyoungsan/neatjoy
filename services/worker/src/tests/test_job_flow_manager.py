"""Check the ordering and failure boundaries of one normal execution."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from config import WorkerConfig
from flows import job_flow
from handlers.registry import HandlerRegistry
from managers import job_flow_manager as module
from managers.job_flow_manager import JobAttemptCommitError, JobClaimRejected, JobFlowManager
from schemas import JobResult
from services.lease_renewal import LeaseRenewalError

from .test_job_attempt_integration import _new_claim_case


@pytest.fixture
def lifecycle(monkeypatch):
    case = _new_claim_case()
    events = []
    commit = Mock()
    close = Mock()
    sessions = []

    @contextmanager
    def transaction():
        events.append("begin")
        try:
            yield
        except BaseException:
            events.append("rollback")
            raise
        events.append("commit")
        commit()

    @contextmanager
    def factory():
        session = SimpleNamespace(begin=transaction)
        sessions.append(session)
        try:
            yield session
        finally:
            events.append("close")
            close()

    repo = Mock()
    repository = Mock(return_value=repo)
    monkeypatch.setattr(module, "JobAttemptRepository", repository)

    def claim_job(**kwargs):
        events.append("claim")
        return SimpleNamespace(**kwargs, state_version=2)

    repo.claim_job.side_effect = claim_job
    repo.finalise_attempt.side_effect = lambda **kwargs: events.append("finalise") or SimpleNamespace(
        status="completed",
    )
    heartbeat = Mock(spec=module.LeaseRenewalService, failure=None)
    heartbeat.start.side_effect = lambda: events.append("start")
    heartbeat.assert_healthy.side_effect = lambda: events.append("healthy")
    heartbeat.stop.side_effect = lambda: events.append("stop")
    renewal = Mock(return_value=heartbeat)
    monkeypatch.setattr(module, "LeaseRenewalService", renewal)
    flow = Mock()
    flow.kickoff.side_effect = lambda: events.append("kickoff") or flow.result
    flow.result = JobResult(
        status="completed", state_version=6,
        job=case.initial_state.jobs[0].model_copy(update={"status": "completed"}),
    )
    constructor = Mock(return_value=flow)
    monkeypatch.setattr(job_flow, "JobFlow", constructor)
    handlers = HandlerRegistry()
    verifier = Mock()
    config = WorkerConfig(openai_api_key="", lease_duration_seconds=87, renewal_interval_seconds=11,
                          database_timeout_seconds=4, lifecycle_timeout_seconds=7)
    manager = JobFlowManager(factory, handlers, worker_id="worker", config=config, verify_reconciliation=verifier)

    def run(**kwargs):
        return manager.run_job(
            ticket_id=case.ticket_id, job_id=case.job_id, expected_state_version=1, **kwargs,
        )

    return SimpleNamespace(
        events=events, run=run, repo=repo, repository=repository, flow=flow, constructor=constructor,
        heartbeat=heartbeat, renewal=renewal, commit=commit, close=close, sessions=sessions,
        handlers=handlers, verifier=verifier, config=config,
    )


def test_manager_rejects_unsafe_configuration_before_claim(monkeypatch):
    monkeypatch.setenv("WORKER_LEASE_DURATION_SECONDS", "60")
    monkeypatch.setenv("WORKER_RENEWAL_INTERVAL_SECONDS", "15")
    monkeypatch.setenv("WORKER_DATABASE_TIMEOUT_SECONDS", "45")
    factory = Mock()
    with pytest.raises(ValueError, match="WORKER_LEASE_DURATION_SECONDS must exceed"):
        JobFlowManager(factory, HandlerRegistry(), worker_id="worker")
    factory.assert_not_called()


def test_commit_then_renew_then_run_then_stop_then_release(lifecycle):
    c = lifecycle
    assert c.run() == c.flow.result
    assert c.events == [
        "begin", "claim", "commit", "close",
        "start", "kickoff", "healthy", "stop",
        "begin", "finalise", "commit", "close",
    ]
    assert len(c.sessions) == 2 and c.sessions[0] is not c.sessions[1]
    c.constructor.assert_called_once()
    c.flow.kickoff.assert_called_once_with()
    claim = c.repo.claim_job.call_args.kwargs
    assert claim["expected_state_version"] == 1
    assert claim["job_attempt_id"] != claim["lease_token"]
    assert claim["lease_duration_seconds"] == c.config.lease_duration_seconds
    assert c.renewal.call_args.kwargs["config"] is c.config
    assert c.renewal.call_args.args[1].job_attempt_id == claim["job_attempt_id"]
    ownership = {k: claim[k] for k in ("job_attempt_id", "job_id", "ticket_id", "lease_token")}
    c.repo.finalise_attempt.assert_called_once_with(**ownership, expected_state_version=6, error=None)


def test_claim_passes_resumption_evidence_and_uses_fresh_ownership(lifecycle):
    c = lifecycle
    previous, response = uuid4(), uuid4()
    for _ in range(2):
        c.run(expected_previous_attempt_id=previous, wait_response_id=response)
    first, second = [call.kwargs for call in c.repo.claim_job.call_args_list]
    assert first["expected_previous_attempt_id"] == previous
    assert first["wait_response_id"] == response
    assert first["job_attempt_id"] != second["job_attempt_id"]
    assert first["lease_token"] != second["lease_token"]
    checks = c.repository.call_args_list[0].kwargs
    assert checks["supports_retry"] == c.handlers.supports_retry
    assert checks["verify_reconciliation"] is c.verifier


def test_rejected_claim_never_starts_heartbeat(lifecycle):
    c = lifecycle
    c.repo.claim_job.side_effect = ValueError("blocked")
    with pytest.raises(JobClaimRejected, match="blocked"):
        c.run()
    assert c.events == ["begin", "rollback", "close"]
    c.renewal.assert_not_called()
    c.constructor.assert_not_called()
    c.repo.finalise_attempt.assert_not_called()


@pytest.mark.parametrize("phase", ["claim", "finalisation"])
@pytest.mark.parametrize("failure", ["commit", "close"])
def test_unconfirmed_write_never_reports_success_or_retries(lifecycle, phase, failure):
    c = lifecycle
    fault = RuntimeError("private connection details")
    getattr(c, failure).side_effect = [fault] if phase == "claim" else [None, fault]
    with pytest.raises(JobAttemptCommitError, match=phase) as caught:
        c.run()
    args = c.repo.claim_job.call_args.kwargs
    assert caught.value.job_attempt_id == args["job_attempt_id"]
    assert caught.value.lease_token == args["lease_token"]
    assert str(args["lease_token"]) not in repr(caught.value)
    assert "private" not in str(caught.value)
    assert c.repo.claim_job.call_count == 1
    assert c.renewal.call_count == c.flow.kickoff.call_count == int(phase == "finalisation")
    assert c.repo.finalise_attempt.call_count == int(phase == "finalisation")


@pytest.mark.parametrize("point", ["start", "flow_init", "kickoff", "assert_healthy", "stop", "late_failure"])
def test_interruption_always_stops_and_never_finalises(lifecycle, point):
    c = lifecycle
    if point == "late_failure":
        c.heartbeat.stop.side_effect = lambda: setattr(c.heartbeat, "failure", "lost while joining")
    elif point == "flow_init":
        c.constructor.side_effect = RuntimeError("flow_init")
    elif point == "kickoff":
        c.flow.kickoff.side_effect = RuntimeError("kickoff")
    else:
        getattr(c.heartbeat, point).side_effect = LeaseRenewalError(point)

    with pytest.raises(RuntimeError, match="lost while joining" if point == "late_failure" else point):
        c.run()
    c.heartbeat.stop.assert_called_once_with()
    c.repo.finalise_attempt.assert_not_called()
    assert len(c.sessions) == 1
    if point == "start":
        c.constructor.assert_not_called()


def test_recovery_required_leaves_attempt_open(lifecycle):
    c = lifecycle
    c.flow.result = c.flow.result.model_copy(update={"status": "recovery_required"})
    assert c.run().status == "recovery_required"
    c.heartbeat.stop.assert_called_once_with()
    c.repo.finalise_attempt.assert_not_called()


@pytest.mark.parametrize("invalid", ["missing", "another_job"])
def test_invalid_result_cannot_release_attempt(lifecycle, invalid):
    c = lifecycle
    if invalid == "missing":
        c.flow.result = None
    else:
        c.flow.result.job.id = uuid4()
    with pytest.raises(ValueError, match="claimed Job"):
        c.run()
    c.heartbeat.stop.assert_called_once_with()
    c.repo.finalise_attempt.assert_not_called()


@pytest.mark.parametrize("failure", ["mismatch", "stale"])
def test_finalisation_refusal_rolls_back_without_retry(lifecycle, failure):
    c = lifecycle
    if failure == "mismatch":
        c.repo.finalise_attempt.side_effect = None
        c.repo.finalise_attempt.return_value.status = "yielded"
    else:
        c.repo.finalise_attempt.side_effect = ValueError("stale version")
    with pytest.raises(ValueError, match="conflicts|stale version"):
        c.run()
    assert c.events[-3:] == ["begin", "rollback", "close"]
    assert c.repo.finalise_attempt.call_count == c.flow.kickoff.call_count == 1
