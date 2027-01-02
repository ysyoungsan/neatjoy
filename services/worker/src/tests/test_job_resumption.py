"""Exercise normal resumption using app-role transactions and persisted evidence."""

from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from backend_core.db.models.appointment import Appointment
from backend_core.db.models.approval import Approval
from backend_core.db.models.input_request import InputRequest
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.job_output import JobOutput
from backend_core.db.models.payment import Payment
from backend_core.db.models.quote import Quote
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.repositories.job_attempt import JobAttemptRepository
from backend_core.repositories.job_discovery import JobDiscoveryRepository
from backend_core.repositories.step_run import StepRunRepository
from backend_core.repositories.ticket import TicketRepository
from backend_core.schemas.recovery_resolution import RecoveryResolution
from backend_core.schemas.workflow import StepResult, WorkflowDefinition
from flows.job_flow import JobFlow
from services.job_recovery import JobRecoveryService

from .test_job_attempt_integration import (
    _assert_rejected, _claim, _end, _expire_lease, _finalise_arguments, _finish_steps,
    _manual_block, _new_claim_case, _ownership, _renew, _seed_unclaimed_job, _snapshot,
    _start_arguments, _validation_result, unclaimed_job,
)


def _next(case):
    return replace(case, attempt_id=uuid4(), lease_token=uuid4())


def _discover(session, case, **checks):
    # Start just before this synthetic Ticket, independent of unrelated test data.
    with session.begin():
        page = JobDiscoveryRepository(session, **checks).discover_jobs(
            limit=1, after_ticket_id=UUID(int=case.ticket_id.int - 1),
        )
        return next((c for c in page.candidates if c["ticket_id"] == case.ticket_id), None)


def _resume(session, case, previous_id, version, response=None, **checks):
    return JobAttemptRepository(session, **checks).claim_job(
        **_ownership(case), worker_id="resuming-worker", expected_state_version=version,
        lease_duration_seconds=300, expected_previous_attempt_id=previous_id,
        wait_response_id=response,
    )


def _start(session, case, version, index=0):
    return StepRunRepository(session).start_step_run(**_start_arguments(case, version, index))


def _finish(session, case, started, result):
    return StepRunRepository(session).finalise_step_run(**_finalise_arguments(
        case, started.state_version, started.step_run_id, result,
    ))


def _release(session, case, version, *, stopping=False):
    _expire_lease(session, case)
    service = JobRecoveryService(session, JobFlow().determine_eligible_step)
    release = service.finalise_pending_attempt if stopping else service.finalise_expired_attempt_without_running_step
    release(ticket_id=case.ticket_id, job_attempt_id=case.attempt_id, expected_state_version=version)


def _repair(session, case, source=None, *, resolution="expired_ownership_released", ticket=None):
    """Seed the committed decision a separate recovery transaction would record."""
    now = session.scalar(select(func.clock_timestamp()))
    attempt = session.get(JobAttempt, case.attempt_id)
    attempt.status, attempt.ended_at = "failed", now
    attempt.lease_expires_at = now
    attempt.error_json = {"code": "lease_expired", "message": "Interrupted"}
    if source is not None:
        run = session.get(StepRun, source.step_run_id)
        run.status, run.ended_at = "failed", now
        run.error_json = attempt.error_json
    attempt.recovery_json = RecoveryResolution(
        resolution=resolution, resolved_at=now, resolved_by="system",
        source_step_run_id=source.step_run_id if source else None, reconciliation_ticket_id=ticket,
    ).model_dump(mode="json")
    session.flush()


@pytest.mark.parametrize("between_steps", [False, True])
def test_resume_after_ownership_release_keeps_snapshot(db_session, unclaimed_job, between_steps):
    case = unclaimed_job
    next_case = _next(case)
    with db_session.begin():
        last = _claim(db_session, case)
        if between_steps:
            started = _start(db_session, case, last.state_version)
            last = _finish(db_session, case, started, _validation_result())
        _release(db_session, case, last.state_version)

    found = _discover(db_session, case)
    assert found["expected_previous_attempt_id"] == case.attempt_id
    assert found["expected_state_version"] == last.state_version
    before = _snapshot(db_session, case)
    with db_session.begin():
        resumed = _resume(db_session, next_case, case.attempt_id, last.state_version)
        assert resumed.attempt_no == 2
        assert resumed.lease_token == next_case.lease_token != case.lease_token
        assert (resumed.state_version, resumed.state_data) == (last.state_version, last.state_data)
    after = _snapshot(db_session, case)
    for table in ("states", "step_runs", "job_outputs"):
        assert before[table] == after[table]
    assert before["job_attempts"][0] in after["job_attempts"]
    assert len(after["job_attempts"]) == 2
    _assert_rejected(db_session, case, lambda: _renew(db_session, case), "not running")
    with db_session.begin():
        started = _start(db_session, next_case, resumed.state_version, int(between_steps))
        assert started.operation_key == f"{case.job_id}:{case.workflow.steps[int(between_steps)].key}"
        if between_steps:
            done = _finish(db_session, next_case, started, StepResult(status="completed"))
            assert _end(db_session, next_case, done.state_version).status == "completed"


@pytest.mark.usefixtures("require_pgmq")
@pytest.mark.parametrize("stopping", ["completed", "declined", "failed"])
def test_release_preserves_terminal_result_for_ticket_closure(db_session, unclaimed_job, stopping):
    case = unclaimed_job
    with db_session.begin():
        claim = _claim(db_session, case)
    last, _ = _finish_steps(db_session, case, claim.state_version, stopping)
    before = _snapshot(db_session, case)
    with db_session.begin():
        _release(db_session, case, last.state_version, stopping=True)
    assert _discover(db_session, case) is None
    after = _snapshot(db_session, case)
    for table in ("states", "step_runs", "job_outputs"):
        assert before[table] == after[table]
    assert after["job_attempts"][0]["recovery_json"]["resolution"] == "expired_ownership_released"
    reason = "unable_to_complete" if stopping == "failed" else stopping
    with db_session.begin():
        closed = TicketRepository(db_session).finalise_ticket(
            case.ticket_id, expected_state_version=last.state_version, closure_reason=reason,
            verify_decision=lambda *_: stopping == "failed",
        )
        assert closed.data["ticket"]["closure_reason"] == reason


@pytest.mark.parametrize("fault,message", [
    ("active", "unfinished JobAttempt"), ("expired", "unfinished JobAttempt"),
    ("missing", "Missing recovery resolution"), ("bad_json", "resolution"),
    ("future", "resolution time"), ("blocked", "execution is blocked"),
    ("old_token", "fresh JobAttempt"), ("old_id", "fresh JobAttempt"),
    ("stale", "Previous JobAttempt mismatch"), ("wrong_version", "State version mismatch"),
    ("gap", "numbering"), ("running_step", "no eligible Step"),
    ("missing_run", "Selected StepRun"), ("bad_output", "JobOutput"),
])
def test_reject_unsafe_resume(db_session, unclaimed_job, fault, message):
    case = unclaimed_job
    candidate = _next(case)
    with db_session.begin():
        claim = _claim(db_session, case)
        if fault not in ("active", "expired"):
            _repair(db_session, case)
        attempt = db_session.get(JobAttempt, case.attempt_id)
        if fault == "expired":
            attempt.lease_expires_at = attempt.started_at
        elif fault == "missing":
            attempt.recovery_json = None
        elif fault == "bad_json":
            attempt.recovery_json = {}
        elif fault == "future":
            attempt.recovery_json = {**attempt.recovery_json,
                                     "resolved_at": (attempt.ended_at + timedelta(days=1)).isoformat()}
        elif fault == "blocked":
            ExecutionBlockRepository(db_session).set_execution_block(case.ticket_id, _manual_block(db_session))
        elif fault == "gap":
            attempt.attempt_no = 3
        elif fault == "old_token":
            candidate = replace(candidate, lease_token=case.lease_token)
        elif fault == "old_id":
            candidate = replace(candidate, attempt_id=case.attempt_id)
        version = claim.state_version
        if fault in ("missing_run", "running_step", "bad_output"):
            data = claim.state_data.model_dump(mode="json")
            if fault == "bad_output":
                data["outputs"]["validation_result"] = str(uuid4())
            else:
                data["jobs"][0]["steps"][0].update(
                    status="completed" if fault == "missing_run" else "running",
                    outcome="valid" if fault == "missing_run" else None, step_run_id=str(uuid4()),
                )
            version += 1
            db_session.add(State(ticket_id=case.ticket_id, version=version, data=data))
    _assert_rejected(db_session, case, lambda: _resume(
        db_session, candidate, uuid4() if fault == "stale" else case.attempt_id,
        1 if fault == "wrong_version" else version,
    ), message)


def test_resume_requires_latest_attempt_even_when_version_unchanged(db_session, unclaimed_job):
    first = unclaimed_job
    second, third = _next(first), _next(first)
    with db_session.begin():
        _claim(db_session, first)
        _release(db_session, first, 2)
        _resume(db_session, second, first.attempt_id, 2)
        _release(db_session, second, 2)
    _assert_rejected(db_session, first, lambda: _resume(
        db_session, third, first.attempt_id, 2,
    ), "Previous JobAttempt mismatch")
    with db_session.begin():
        claim = _resume(db_session, third, second.attempt_id, 2)
        assert claim.attempt_no == 3 and claim.state_version == 2


def _custom_case(session, first=None, second=None):
    case = _new_claim_case()
    data = case.workflow.model_dump(mode="json")
    data["schema_version"] = 3
    data["steps"][0].update(first or {})
    data["steps"][1].update(second or {})
    case = replace(case, workflow=WorkflowDefinition.model_validate(data))
    _seed_unclaimed_job(session, case)
    return case


def _retry_state(session, case, started):
    data = started.state_data.model_dump(mode="json")
    data["jobs"][0]["steps"][0].update(status="idle", step_run_id=None)
    session.add(State(ticket_id=case.ticket_id, version=started.state_version + 1, data=data))


@pytest.mark.parametrize("problem", ["unsafe", "wrong_source", "manual", "delay", "exhausted", "release"])
def test_retry_is_bound_to_source_policy_and_budget(db_session, problem):
    policy = {"policy": "retry", "max_retries": 1,
              "retry_delay_seconds": 600 if problem == "delay" else 0}
    with db_session.begin():
        case = _custom_case(db_session, {"recovery": None if problem == "manual" else policy})
        _claim(db_session, case)
        started = _start(db_session, case, 2)
        _repair(db_session, case, started, resolution="step_retry_allowed")
        _retry_state(db_session, case, started)
        attempt = db_session.get(JobAttempt, case.attempt_id)
        if problem == "wrong_source":
            attempt.recovery_json = {**attempt.recovery_json, "source_step_run_id": str(uuid4())}
        elif problem == "release":
            attempt.recovery_json = {k: v for k, v in attempt.recovery_json.items()
                                     if k != "source_step_run_id"}
            attempt.recovery_json = {**attempt.recovery_json, "resolution": "expired_ownership_released"}
    version = 4
    if problem == "exhausted":
        with db_session.begin():
            previous, case = case, _next(case)
            _resume(db_session, case, previous.attempt_id, version, supports_retry=lambda key: True)
            started = _start(db_session, case, version)
            _repair(db_session, case, started, resolution="step_retry_allowed")
            _retry_state(db_session, case, started)
            version += 2
    assert _discover(db_session, case, supports_retry=lambda key: problem != "unsafe") is None
    _assert_rejected(db_session, case, lambda: _resume(
        db_session, _next(case), case.attempt_id, version,
        supports_retry=lambda key: problem != "unsafe",
    ), "Step retry is not permitted|interrupted Step")


def test_retry_survives_another_expiry_before_start(db_session):
    with db_session.begin():
        case = _custom_case(db_session, {"recovery": {"policy": "retry", "max_retries": 1}})
        _claim(db_session, case)
        first = _start(db_session, case, 2)
        _expire_lease(db_session, case)
        service = JobRecoveryService(db_session, JobFlow().determine_eligible_step,
                                     supports_retry=lambda key: key == "validate_request")
        service.finalise_expired_attempt_with_running_step(
            ticket_id=case.ticket_id, job_attempt_id=case.attempt_id, expected_state_version=first.state_version,
        )
    second, third = _next(case), _next(case)
    checks = dict(supports_retry=lambda key: key == "validate_request")
    with db_session.begin():
        _resume(db_session, second, case.attempt_id, 4, **checks)
        _release(db_session, second, 4)
    _assert_rejected(db_session, case, lambda: _resume(
        db_session, third, second.attempt_id, 4,
    ), "Step retry is not permitted")
    with db_session.begin():
        claim = _resume(db_session, third, second.attempt_id, 4, **checks)
        assert claim.attempt_no == 3
        retry = _start(db_session, third, 4)
        assert retry.step_run_id != first.step_run_id
        assert retry.operation_key == first.operation_key
        assert db_session.get(StepRun, first.step_run_id).status == "failed"


def _input_wait(session, case, *, expired=False):
    _claim(session, case)
    started = _start(session, case, 2)
    now = session.scalar(select(func.clock_timestamp()))
    request = InputRequest(id=uuid4(), step_run_id=started.step_run_id, question="Access?",
                           status="responded", response_json={"answer": "Yes"}, responded_at=now)
    session.add(request)
    waiting = _finish(session, case, started, StepResult(status="waiting"))
    if expired:
        _release(session, case, waiting.state_version, stopping=True)
    else:
        _end(session, case, waiting.state_version)
    return request.id


@pytest.mark.parametrize("problem", [
    None, "pending", "cancelled", "no_data", "other", "missing", "expired_owner", "legacy_expiry",
])
def test_only_exact_responded_input_resumes(db_session, problem):
    with db_session.begin():
        case = _custom_case(db_session, {"type": "input_request"})
        response = _input_wait(db_session, case, expired=problem in ("expired_owner", "legacy_expiry"))
        request = db_session.get(InputRequest, response)
        if problem in ("pending", "cancelled"):
            request.status = problem
        if problem == "no_data":
            request.response_json = None
        if problem == "legacy_expiry":
            db_session.get(JobAttempt, case.attempt_id).recovery_json = None
    candidate = _next(case)
    found = _discover(db_session, case)
    if problem in ("pending", "cancelled", "no_data"):
        assert found is None
    else:
        assert found["wait_response_id"] == response
    if problem not in (None, "expired_owner", "legacy_expiry"):
        response = uuid4() if problem == "other" else None if problem == "missing" else response
        _assert_rejected(db_session, case, lambda: _resume(
            db_session, candidate, case.attempt_id, 4, response,
        ), "valid response|response ID")
        return
    with db_session.begin():
        claim = _resume(db_session, candidate, case.attempt_id, 4, response)
        assert claim.attempt_no == 2 and claim.state_version == 5
        job = claim.state_data.jobs[0]
        assert job.status == "running" and job.steps[0].status == "idle"
        assert job.steps[0].step_run_id is None
        assert db_session.get(StepRun, request.step_run_id).status == "yielded"
        new_run = _start(db_session, candidate, 5)
        assert new_run.step_run_id != request.step_run_id
        _finish(db_session, candidate, new_run, _validation_result())
    _assert_rejected(db_session, case, lambda: _resume(
        db_session, _next(case), case.attempt_id, 4, response,
    ), "State version mismatch")


def test_rollback_releases_wait_for_another_worker(db_session):
    with db_session.begin():
        case = _custom_case(db_session, {"type": "input_request"})
        response = _input_wait(db_session, case)
    before = _snapshot(db_session, case)
    with pytest.raises(RuntimeError, match="rollback"):
        with db_session.begin():
            claim = _resume(db_session, _next(case), case.attempt_id, 4, response)
            assert claim.wait_response_id == response and claim.attempt_no == 2
            raise RuntimeError("rollback")
    assert _snapshot(db_session, case) == before
    with db_session.begin():
        winner = _resume(db_session, _next(case), case.attempt_id, 4, response)
        assert winner.wait_response_id == response
        assert winner.attempt_no == 2 and winner.state_version == 5
    _assert_rejected(db_session, case, lambda: _resume(
        db_session, _next(case), case.attempt_id, 4, response,
    ), "State version mismatch")


def test_interruption_after_reserving_response_before_step_start(db_session):
    with db_session.begin():
        first = _custom_case(db_session, {"type": "input_request"})
        response = _input_wait(db_session, first)
        second, third = _next(first), _next(first)
        accepted = _resume(db_session, second, first.attempt_id, 4, response)
        _release(db_session, second, accepted.state_version)
    found = _discover(db_session, first)
    assert found["expected_previous_attempt_id"] == second.attempt_id
    assert found["expected_state_version"] == 5 and found["wait_response_id"] == response
    _assert_rejected(db_session, first, lambda: _resume(
        db_session, third, second.attempt_id, 5, uuid4(),
    ), "valid response")
    with db_session.begin():
        claim = _resume(db_session, third, second.attempt_id, 5, response)
        assert claim.state_version == accepted.state_version == 5
        assert claim.attempt_no == 3
        assert _start(db_session, third, 5).operation_key == f"{first.job_id}:validate_request"


def _quote(session, case, revision=1):
    quote = Quote(id=uuid4(), ticket_id=case.ticket_id, revision=revision,
                  status="offered", scope_json={}, terms_json={}, total_minor=12500, currency="AUD")
    session.add(quote)
    session.flush()
    return quote


def _reference(entity, row):
    return {"entity": entity, "id": str(row.id)}


def _declaration(entity):
    return {"key": entity.lower(), "type": "reference", "entity": entity}


@pytest.mark.parametrize("decision", ["approved", "declined", "pending", "superseded", "wrong_target"])
def test_wait_for_exact_quote_approval(db_session, decision):
    with db_session.begin():
        case = _custom_case(db_session, {"outputs": [_declaration("Quote")]},
                            {"type": "approval", "outputs": [_declaration("Approval")],
                             "transitions": {"approved": "$completed", "declined": "$declined"}})
        quote = _quote(db_session, case)
        _claim(db_session, case)
        first = _start(db_session, case, 2)
        _finish(db_session, case, first, StepResult(
            status="completed", outcome="valid", outputs={"quote": _reference("Quote", quote)},
        ))
        started = _start(db_session, case, 4, 1)
        now = db_session.scalar(select(func.clock_timestamp()))
        approval_id = uuid4()
        approval = Approval(
            id=approval_id, requested_by_step_run_id=started.step_run_id, ticket_id=case.ticket_id,
            target_type="Quote", target_id=uuid4() if decision == "wrong_target" else quote.id,
            decision_maker="customer", requested_at=now, decided_at=None if decision == "pending" else now,
            decision=decision if decision in ("pending", "declined") else "approved",
        )
        db_session.add(approval)
        if decision == "superseded":
            _quote(db_session, case, 2)
        outputs = {"approval": _reference("Approval", approval)}
        saved = _finish(db_session, case, started, StepResult(status="waiting", outputs=outputs))
        _end(db_session, case, saved.state_version)
    candidate = _next(case)
    found = _discover(db_session, case)
    if decision not in ("approved", "declined"):
        assert found is None
        _assert_rejected(db_session, case, lambda: _resume(
            db_session, candidate, case.attempt_id, saved.state_version, approval_id,
        ), "valid response")
        return
    assert found["wait_response_id"] == approval_id
    with db_session.begin():
        claim = _resume(db_session, candidate, case.attempt_id, saved.state_version, approval_id)
        assert claim.state_data.outputs == saved.state_data.outputs
        resumed = _start(db_session, candidate, claim.state_version, 1)
        done = _finish(db_session, candidate, resumed, StepResult(
            status="completed", outcome=decision, outputs=outputs,
        ))
        assert done.state_data.outputs == saved.state_data.outputs
        assert done.state_data.jobs[0].outcome == ("declined" if decision == "declined" else None)
        _end(db_session, candidate, done.state_version)
    assert len(_snapshot(db_session, case)["job_outputs"]) == 2


@pytest.mark.parametrize("status", ["pending", "succeeded", "wrong_payment"])
def test_payment_wait_reuses_selected_payment(db_session, status):
    with db_session.begin():
        case = _custom_case(db_session, {"outputs": [_declaration("Appointment"), _declaration("Payment")]},
                            {"type": "event", "handler": "await_payment",
                             "inputs": [{"key": "payment", "source": "output"}]})
        quote = _quote(db_session, case)
        now = db_session.scalar(select(func.clock_timestamp()))
        appointment = Appointment(id=uuid4(), ticket_id=case.ticket_id, quote_id=quote.id,
                                  starts_at=now + timedelta(days=1), ends_at=now + timedelta(days=2),
                                  status="held", hold_expires_at=now + timedelta(minutes=30))
        db_session.add(appointment)
        db_session.flush()
        payment_id = uuid4()
        payment = Payment(id=payment_id, appointment_id=appointment.id, purpose="charge",
                          provider="test", provider_reference=uuid4().hex, amount_minor=12500,
                          currency="AUD", idempotency_key=uuid4().hex,
                          status="pending" if status == "pending" else "succeeded",
                          paid_at=None if status == "pending" else now)
        db_session.add(payment)
        _claim(db_session, case)
        first = _start(db_session, case, 2)
        _finish(db_session, case, first, StepResult(status="completed", outcome="valid", outputs={
            "appointment": _reference("Appointment", appointment), "payment": _reference("Payment", payment),
        }))
        started = _start(db_session, case, 4, 1)
        saved = _finish(db_session, case, started, StepResult(status="waiting"))
        _end(db_session, case, saved.state_version)
    candidate = _next(case)
    found = _discover(db_session, case)
    if status == "pending":
        assert found is None
    else:
        assert found["wait_response_id"] == payment_id
    if status != "succeeded":
        _assert_rejected(db_session, case, lambda: _resume(
            db_session, candidate, case.attempt_id, saved.state_version,
            uuid4() if status == "wrong_payment" else payment_id,
        ), "valid response")
        return
    with db_session.begin():
        claim = _resume(db_session, candidate, case.attempt_id, saved.state_version, payment_id)
        assert claim.state_data.outputs == saved.state_data.outputs
        resumed = _start(db_session, candidate, claim.state_version, 1)
        assert resumed.operation_key == started.operation_key
        again = _finish(db_session, candidate, resumed, StepResult(status="waiting"))
        _end(db_session, candidate, again.state_version)
    assert _discover(db_session, case) is None
    _assert_rejected(db_session, case, lambda: _resume(
        db_session, _next(candidate), candidate.attempt_id, again.state_version, payment_id,
    ), "Payment response already reserved")


def test_retry_cannot_target_a_later_idle_step(db_session):
    with db_session.begin():
        case = _custom_case(db_session, {"recovery": {"policy": "retry", "max_retries": 1}})
        _claim(db_session, case)
        started = _start(db_session, case, 2)
        _repair(db_session, case, started, resolution="step_retry_allowed")
        _retry_state(db_session, case, started)
        run = db_session.get(StepRun, started.step_run_id)
        run.step_key = "generate_quote"
        run.operation_key = f"{case.job_id}:generate_quote"
    _assert_rejected(db_session, case, lambda: _resume(
        db_session, _next(case), case.attempt_id, 4, supports_retry=lambda key: True,
    ), "History exists beyond the eligible Step")


def test_verified_completion_requires_evidence_and_skips_original_step(db_session, unclaimed_job):
    case = unclaimed_job
    reconciliation = uuid4()
    with db_session.begin():
        _claim(db_session, case)
        started = _start(db_session, case, 2)
        _repair(db_session, case, started, resolution="confirmed_completed", ticket=reconciliation)
        data = started.state_data.model_dump(mode="json")
        data["jobs"][0]["steps"][0].update(status="completed", outcome="valid")
        output = JobOutput(id=uuid4(), job_id=case.job_id, key="validation_result", type="value",
                           produced_by_step_run_id=started.step_run_id, value_json={"valid": True})
        db_session.add(output)
        data["outputs"]["validation_result"] = str(output.id)
        db_session.add(State(ticket_id=case.ticket_id, version=4, data=data))

    def verified(session, ticket_id, attempt, run, resolution):
        return (session is db_session and ticket_id == case.ticket_id and attempt.id == case.attempt_id
                and run.id == started.step_run_id and resolution.reconciliation_ticket_id == reconciliation)

    candidate = _next(case)
    assert _discover(db_session, case) is None
    assert _discover(db_session, case, verify_reconciliation=verified)["expected_previous_attempt_id"] == case.attempt_id
    _assert_rejected(db_session, case, lambda: _resume(
        db_session, candidate, case.attempt_id, 4,
    ), "verified reconciliation evidence")
    with db_session.begin():
        claim = _resume(db_session, candidate, case.attempt_id, 4, verify_reconciliation=verified)
        assert claim.state_version == 4
        assert _start(db_session, candidate, 4, 1).operation_key == f"{case.job_id}:generate_quote"
        assert db_session.get(StepRun, started.step_run_id).status == "failed"
