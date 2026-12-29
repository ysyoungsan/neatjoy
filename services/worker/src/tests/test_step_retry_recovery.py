"""Real recovery and normal claims on migrated, isolated PostgreSQL."""

from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend_core.db.models import JobAttempt, StepRun, Ticket
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.recovery_resolution import RecoveryResolution
from flows.job_flow import JobFlow
from handlers.registry import HandlerRegistry
from services.job_recovery import JobRecoveryService

from .test_job_attempt_integration import (
    _assert_rejected, _claim, _expire_lease, _snapshot, _validation_result,
)
from .test_job_resumption import (
    _custom_case, _discover, _finish, _input_wait, _next, _resume, _start,
)
from .test_recovery_discovery import _discover as discover_recovery


def _service(session, *, safe=True):
    handlers = HandlerRegistry()
    for key in ("validate_request", "generate_quote"):
        handlers.register(key, Mock(), retry_safe=safe)
    return JobRecoveryService(session, JobFlow().determine_eligible_step, supports_retry=handlers.supports_retry)


def _interrupt(session, *, policy="retry", limit=1, delay=0, second=False):
    step = {"recovery": {"policy": policy, "max_retries": limit, "retry_delay_seconds": delay}}
    with session.begin():
        case = _custom_case(session, second=step) if second else _custom_case(session, first=step)
        claim = _claim(session, case)
        started = _start(session, case, claim.state_version)
        if second:
            done = _finish(session, case, started, _validation_result())
            started = _start(session, case, done.state_version, 1)
        _expire_lease(session, case)
    return case, started


def _recover(session, service, case, started):
    with session.begin():
        return service.finalise_expired_attempt_with_running_step(
            ticket_id=case.ticket_id, job_attempt_id=case.attempt_id, expected_state_version=started.state_version,
        )


def test_immediate_retry_preserves_prefix_and_leaves_execution_to_normal_claim(db_session):
    service = _service(db_session)
    case, started = _interrupt(db_session, second=True)
    before = _snapshot(db_session, case)
    result = _recover(db_session, service, case, started)
    after = _snapshot(db_session, case)
    assert result.status == "failed"
    assert after["tickets"][0]["execution_block"] is None
    assert after["states"][:-1] == before["states"]
    assert after["job_outputs"] == before["job_outputs"]
    assert len(after["job_attempts"]) == 1 and len(after["step_runs"]) == 2
    owner = after["job_attempts"][0]
    source = next(r for r in after["step_runs"] if r["id"] == started.step_run_id)
    assert owner["status"] == source["status"] == "failed"
    assert owner["error_json"] == source["error_json"]
    assert source["error_json"]["code"] == "lease_expired"
    decision = RecoveryResolution.model_validate(owner["recovery_json"])
    assert decision.resolution == "step_retry_allowed" and decision.source_step_run_id == source["id"]
    assert decision.resolved_by == "system" and decision.resolved_at >= source["ended_at"]
    expected = started.state_data.model_dump(mode="json")
    expected["jobs"][0]["steps"][1].update(status="idle", step_run_id=None, outcome=None)
    assert after["states"][-1]["data"] == expected
    with db_session.begin():
        assert service.assess(case.ticket_id).disposition == "recovery_not_required"
        assert discover_recovery(db_session, case) is None
    assert _discover(db_session, case) is None
    supports = dict(supports_retry=lambda key: key == "generate_quote")
    found = _discover(db_session, case, **supports)
    assert found["expected_state_version"] == started.state_version + 1
    other = _next(case)
    with db_session.begin():
        claim = _resume(db_session, other, case.attempt_id, found["expected_state_version"], **supports)
        retry = _start(db_session, other, claim.state_version, 1)
        assert retry.operation_key == started.operation_key and retry.step_run_id != started.step_run_id
        assert db_session.get(StepRun, started.step_run_id).status == "failed"


@pytest.mark.parametrize("policy,safe,expected", [
    ("manual", True, "manual"), ("reconcile", True, "reconcile"), ("retry", False, "manual"),
])
def test_unverified_effect_never_retries(db_session, policy, safe, expected):
    case, started = _interrupt(db_session, policy=policy, limit=0 if policy == "manual" else 1)
    service = _service(db_session, safe=safe)
    _recover(db_session, service, case, started)
    rows = _snapshot(db_session, case)
    block = ExecutionBlock.model_validate(rows["tickets"][0]["execution_block"])
    assert block.policy == expected and block.source_step_run_id == started.step_run_id
    assert rows["job_attempts"][0]["recovery_json"] is None
    assert rows["states"][-1]["version"] == started.state_version
    assert _discover(db_session, case, supports_retry=lambda _: True) is None
    _assert_rejected(db_session, case, lambda: service.resolve_step_retry(
        ticket_id=case.ticket_id, block_id=block.id,
    ), "retry block")


def test_unrepresentable_delay_stays_on_manual_hold(db_session):
    case, started = _interrupt(db_session, delay=10**16)
    _recover(db_session, _service(db_session), case, started)
    rows = _snapshot(db_session, case)
    assert rows["tickets"][0]["execution_block"]["policy"] == "manual"
    assert rows["job_attempts"][0]["recovery_json"] is None


@pytest.mark.parametrize("limit", [1, 2])
def test_only_a_new_run_consumes_a_retry(db_session, limit):
    service = _service(db_session)
    case, started = _interrupt(db_session, limit=limit)
    for _ in range(limit):
        _recover(db_session, service, case, started)
        previous, case = case, _next(case)
        with db_session.begin():
            claim = _resume(db_session, case, previous.attempt_id, started.state_version + 1,
                            supports_retry=lambda _: True)
            started = _start(db_session, case, claim.state_version)
            _expire_lease(db_session, case)
    _recover(db_session, service, case, started)
    rows = _snapshot(db_session, case)
    assert len(rows["step_runs"]) == limit + 1
    assert {r["operation_key"] for r in rows["step_runs"]} == {started.operation_key}
    assert sum(a["recovery_json"] is not None for a in rows["job_attempts"]) == limit
    block = ExecutionBlock.model_validate(rows["tickets"][0]["execution_block"])
    assert block.policy == "manual" and block.source_step_run_id == started.step_run_id
    assert rows["states"][-1]["version"] == started.state_version
    assert _discover(db_session, case, supports_retry=lambda _: True) is None


def _delayed(session):
    service = _service(session)
    case, started = _interrupt(session, delay=300)
    _recover(session, service, case, started)
    with session.begin():
        block = service.assess(case.ticket_id).block
        assert block.policy == "retry" and block.source_step_run_id == started.step_run_id
        assert block.not_before == block.created_at + timedelta(seconds=300)
        assert session.get(JobAttempt, case.attempt_id).recovery_json is None
        assert discover_recovery(session, case) is None
    return service, case, started, block


def _make_due(session, case, block):
    # Move the synthetic interruption into the past without sleeping or
    # changing the database clock, preserving the full configured delay.
    shift = timedelta(seconds=301)
    with session.begin():
        attempt = session.get(JobAttempt, case.attempt_id)
        run = session.get(StepRun, block.source_step_run_id)
        attempt.started_at -= shift
        attempt.ended_at -= shift
        attempt.lease_expires_at -= shift
        run.started_at -= shift
        run.ended_at -= shift
        delayed = block.model_copy(update={
            "created_at": block.created_at - shift, "not_before": block.not_before - shift,
        })
        session.get(Ticket, case.ticket_id).execution_block = delayed.model_dump(mode="json")


def test_delay_discovery_rollback_and_exactly_once_release(db_session):
    service, case, started, block = _delayed(db_session)
    args = dict(ticket_id=case.ticket_id, block_id=block.id)
    _assert_rejected(db_session, case, lambda: service.resolve_step_retry(**args), "not due")
    _make_due(db_session, case, block)
    with db_session.begin():
        candidate = discover_recovery(db_session, case)
        assert candidate.kind == "retry" and candidate.block_id == block.id
    assert _discover(db_session, case, supports_retry=lambda _: True) is None
    before = _snapshot(db_session, case)
    with pytest.raises(RuntimeError, match="rollback"), db_session.begin():
        service.resolve_step_retry(**args)
        raise RuntimeError("rollback")
    assert _snapshot(db_session, case) == before
    with db_session.begin():
        assert service.resolve_step_retry(**args) == started.state_version + 1
    _assert_rejected(db_session, case, lambda: service.resolve_step_retry(**args), "no longer present")
    assert _discover(db_session, case, supports_retry=lambda _: True)["expected_previous_attempt_id"] == case.attempt_id


@pytest.mark.parametrize("fault", [
    "changed_id", "unsafe", "wrong_source", "resolved", "shortened_delay", "bad_key", "noncanonical",
])
def test_delayed_release_rechecks_evidence(db_session, fault):
    service, case, started, block = _delayed(db_session)
    if fault != "shortened_delay":
        _make_due(db_session, case, block)
    with db_session.begin():
        ticket = db_session.get(Ticket, case.ticket_id)
        if fault == "changed_id":
            ticket.execution_block = {**ticket.execution_block, "id": str(uuid4())}
        elif fault == "unsafe":
            service = _service(db_session, safe=False)
        elif fault == "wrong_source":
            ticket.execution_block = {**ticket.execution_block, "source_step_run_id": str(uuid4())}
        elif fault == "resolved":
            db_session.get(JobAttempt, case.attempt_id).recovery_json = {
                "resolution": "expired_ownership_released", "resolved_by": "system",
                "resolved_at": ticket.execution_block["created_at"],
            }
        elif fault == "shortened_delay":
            ticket.execution_block = {**ticket.execution_block, "not_before": ticket.execution_block["created_at"]}
        elif fault == "bad_key":
            db_session.get(StepRun, started.step_run_id).operation_key = "other"
        elif fault == "noncanonical":
            original = ticket.execution_block["created_at"]
            ticket.execution_block = {**ticket.execution_block, "created_at": original.replace("Z", "+00:00")}
    _assert_rejected(db_session, case, lambda: service.resolve_step_retry(
        ticket_id=case.ticket_id, block_id=block.id,
    ), "retry|Retry|StepRun|block has changed")


def test_retry_after_wait_keeps_exact_response_and_does_not_count_yield_as_retry(db_session):
    with db_session.begin():
        first = _custom_case(db_session, {"type": "input_request", "recovery": {"policy": "retry", "max_retries": 1}})
        response = _input_wait(db_session, first)
        case = _next(first)
        resumed = _resume(db_session, case, first.attempt_id, 4, response)
        started = _start(db_session, case, resumed.state_version)
        _expire_lease(db_session, case)
    _recover(db_session, _service(db_session), case, started)
    checks = dict(supports_retry=lambda _: True)
    assert _discover(db_session, case, **checks)["wait_response_id"] == response
    other = _next(case)
    _assert_rejected(db_session, case, lambda: _resume(
        db_session, other, case.attempt_id, started.state_version + 1, uuid4(), **checks,
    ), "valid response")
    with db_session.begin():
        claim = _resume(db_session, other, case.attempt_id, started.state_version + 1, response, **checks)
        assert claim.wait_response_id == response
        assert _start(db_session, other, claim.state_version).operation_key == started.operation_key
