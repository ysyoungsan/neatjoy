"""Exercise real T1 and T2 execution with independent PostgreSQL sessions and mock providers."""

from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models import JobAttempt, JobOutput, Ticket
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.repositories.recovery import RecoveryCandidate
from backend_core.schemas.reconciliation import ReconciliationEvidence, ReconciliationResult
from backend_core.schemas.recovery import RecoveryConfig
from backend_core.schemas.workflow import StepResult
from backend_core.services.ticket_service import TicketService
from config import RecoveryBudgetConfig, WorkerConfig
from handlers import registration
from handlers.registry import HandlerRegistry
from managers.job_flow_manager import JobFlowManager
from managers.ticket_flow_manager import TicketFlowManager

from .disposable_postgres import DISPOSABLE_QUEUE_TESTS
from .test_job_attempt_integration import _read_execution_rows, _validation_result
from .test_reconciliation_ticket import _configure, _investigation
from .test_step_retry_recovery import _service
from .test_ticket import _ticket_events
from .test_worker_integration import _interrupt_step, _rows, _seed, build


pytestmark = DISPOSABLE_QUEUE_TESTS


def _finding(engine, inputs, outcome="confirmed_completed", *, result=None, age_days=0, **evidence):
    if outcome == "confirmed_completed" and result is None:
        result = _validation_result()
    # Both ends of the evidence window use PostgreSQL time. The host clock can differ.
    with Session(engine) as session:
        observed_at = session.scalar(select(func.clock_timestamp())) - timedelta(days=age_days)
    data = dict(source="provider", operation_key=inputs["operation_key"],
                reference="receipt-123", observed_at=observed_at)
    return ReconciliationResult(
        source_step_run_id=inputs["source_step_run_id"],
        reconciliation_step_run_id=inputs["reconciliation_step_run_id"],
        outcome=outcome, step_result=result, evidence=[ReconciliationEvidence(**{**data, **evidence})],
    )


def _setup(engine, *, retry_safe=True, retries=1, delay=0, attempts=1, interval=0, manual=False):
    policy = RecoveryConfig(policy="manual") if manual else RecoveryConfig(
        policy="reconcile", max_retries=retries, retry_delay_seconds=delay,
    )
    case = _seed(engine, recovery=policy)
    started = _interrupt_step(engine, case)
    with Session(engine) as session, session.begin():
        _configure(session)
        service = _service(session)
        candidate = RecoveryCandidate(case.ticket_id, "expired_attempt", job_attempt_id=case.attempt_id)
        assert service.recover_candidate(candidate) == ("manual" if manual else "requested")
        block = service.assess(case.ticket_id).block
        if manual:
            TicketService(session).create_reconciliation_ticket(
                ticket_id=case.ticket_id, block_id=block.id, initiated_by="owner",
                owner_id=uuid4(), verify_owner=lambda *_: True,
            )
        investigation = _investigation(session, block).id
    first, second = Mock(return_value=_validation_result()), Mock(return_value=StepResult(status="completed"))
    finding = partial(_finding, engine)
    probe = Mock(side_effect=finding)
    verify = Mock(side_effect=lambda inputs, finding: finding.evidence[0].reference == "receipt-123")
    handlers = HandlerRegistry()
    handlers.register(case.workflow.steps[0].handler, first, retry_safe=retry_safe,
                      reconciliation_handler=probe, verify_evidence=verify)
    handlers.register(case.workflow.steps[1].handler, second)
    budget = RecoveryBudgetConfig(reconciliation_max_attempts=attempts, reconciliation_delay_seconds=interval)
    jobs = JobFlowManager(lambda: Session(engine), handlers, worker_id="test",
                          config=WorkerConfig(openai_api_key="", recovery_budget=budget))
    return SimpleNamespace(
        case=case, t2=investigation, block=block, started=started, before=_rows(engine, case),
        first=first, second=second, probe=probe, verify=verify, finding=finding,
        jobs=jobs, manager=TicketFlowManager(jobs),
    )


def _audit(engine, item):
    with Session(engine) as session:
        return _read_execution_rows(session, item.t2)


@pytest.mark.parametrize("manual", [False, True])
def test_polling_resumes_after_investigation_even_after_restart(postgres_engine, build, manual, monkeypatch):
    item = _setup(postgres_engine, manual=manual)
    budget = RecoveryBudgetConfig(reconciliation_max_attempts=0 if manual else 1)
    first, second = item.case.workflow.steps
    monkeypatch.setattr(registration.HandlerRegistryFactory, "registrations", lambda factory: (
        dict(key=first.handler, handler=item.first, reconciliation_handler=item.probe, verify_evidence=item.verify),
        dict(key=second.handler, handler=item.second),
    ))
    assert build(recovery_budget=budget).poll_once()
    assert _audit(postgres_engine, item)["states"][-1]["data"]["ticket"]["status"] == "closed"
    worker = build(recovery_budget=budget)
    assert worker.poll_once()
    closed = _rows(postgres_engine, item.case)
    assert closed["states"][-1]["data"]["ticket"]["status"] == "closed"
    assert worker.poll_once()
    assert _rows(postgres_engine, item.case) == closed
    item.probe.assert_called_once()
    item.verify.assert_called_once()
    assert len(item.probe.call_args.args) == 1
    assert len(item.verify.call_args.args) == 2
    item.first.assert_not_called()
    item.second.assert_called_once()
    assert item.second.call_args.args[1].ticket_id == item.case.ticket_id


@pytest.mark.parametrize("outcome", ["completed", "declined", "no_effect"])
def test_apply_once_then_resume_through_normal_execution(postgres_engine, outcome):
    item = _setup(postgres_engine)
    if outcome == "declined":
        item.probe.side_effect = lambda data: item.finding(data, result=_validation_result(declined=True))
    if outcome == "no_effect":
        item.probe.side_effect = lambda data: item.finding(data, "confirmed_no_effect")
    assert item.manager.run_ticket(item.t2).disposition == "closed"
    rows = _rows(postgres_engine, item.case)
    audit = _audit(postgres_engine, item)
    assert rows["step_runs"] == item.before["step_runs"]
    assert rows["states"][:-1] == item.before["states"]
    assert rows["tickets"][0]["execution_block"] is None
    owner, = rows["job_attempts"]
    assert owner["status"] == "failed" and owner["error_json"] == item.before["job_attempts"][0]["error_json"]
    decision = owner["recovery_json"]
    assert decision["reconciliation_ticket_id"] == str(item.t2)
    assert decision["source_step_run_id"] == str(item.started.step_run_id)
    saved = rows["states"][-1]["data"]["jobs"][0]
    evidence, = audit["job_outputs"]
    assert evidence["produced_by_step_run_id"] == audit["step_runs"][0]["id"]
    assert evidence["value_json"]["disposition"] == "applied"
    if outcome == "no_effect":
        assert decision["resolution"] == "step_retry_allowed"
        assert saved["steps"][0]["status"] == "idle" and saved["steps"][0]["step_run_id"] is None
        assert not rows["job_outputs"]
    else:
        assert decision["resolution"] == "confirmed_completed"
        assert saved["steps"][0]["status"] == "completed"
        assert saved["steps"][0]["step_run_id"] == str(item.started.step_run_id)
        assert saved["status"] == ("completed" if outcome == "declined" else "running")
        output, = rows["job_outputs"]
        assert output["produced_by_step_run_id"] == item.started.step_run_id
        assert output["value_json"] == {"valid": outcome != "declined"}
    assert item.manager.run_ticket(item.t2).disposition == "no_work"
    assert _rows(postgres_engine, item.case) == rows
    with Session(postgres_engine) as session, session.begin():
        assert _service(session).assess(item.case.ticket_id).disposition == "recovery_not_required"
        # Repairing T1 advances its State without changing its Ticket status.
        assert _ticket_events(session, item.case.ticket_id) == []
        assert [event["message_type"] for event in _ticket_events(session, item.t2)] == ["ticket_status_changed"] * 3
    item.first.assert_not_called()
    item.second.assert_not_called()
    result = item.manager.run_ticket(item.case.ticket_id)
    assert result.disposition == "closed"
    assert result.closure_reason == ("declined" if outcome == "declined" else "completed")
    assert item.first.call_count == int(outcome == "no_effect")
    assert item.second.call_count == int(outcome != "declined")
    item.probe.assert_called_once()
    item.verify.assert_called_once()


@pytest.mark.parametrize("fault", [
    "wrong_operation", "bad_reference", "wrong_source", "wrong_probe", "future", "stale", "missing_output",
    "bad_transition", "unsafe", "no_budget", "delay", "timeout", "unresolved",
])
def test_unproven_or_unsafe_finding_keeps_original_unchanged(postgres_engine, fault):
    item = _setup(postgres_engine, retry_safe=fault != "unsafe", retries=int(fault != "no_budget"),
                  delay=300 if fault == "delay" else 0)

    def probe(data):
        if fault == "timeout":
            raise TimeoutError("private provider details")
        if fault in ("no_budget", "unsafe", "delay"):
            return item.finding(data, "confirmed_no_effect")
        if fault == "unresolved":
            return item.finding(data, "unresolved")
        if fault == "wrong_operation":
            return item.finding(data, operation_key="other")
        if fault == "bad_reference":
            return item.finding(data, reference="unknown")
        if fault in ("wrong_source", "wrong_probe"):
            data["source_step_run_id" if fault == "wrong_source" else "reconciliation_step_run_id"] = uuid4()
        if fault in ("future", "stale"):
            return item.finding(data, age_days=-1 if fault == "future" else 1)
        if fault == "missing_output":
            return item.finding(data, result=StepResult(status="completed", outcome="valid"))
        if fault == "bad_transition":
            return item.finding(data, result=_validation_result().model_copy(update={"outcome": "bad"}))
        return item.finding(data)

    item.probe.side_effect = probe
    assert item.manager.run_ticket(item.t2).disposition == "waiting"
    assert item.manager.run_ticket(item.t2).disposition == "no_work"
    assert _rows(postgres_engine, item.case) == item.before
    assert item.jobs.discover_ticket(item.case.ticket_id) is None
    assert "private provider details" not in str(_audit(postgres_engine, item))
    item.first.assert_not_called()
    item.probe.assert_called_once()


def test_repeat_probe_reuses_ticket_and_keeps_each_finding(postgres_engine):
    item = _setup(postgres_engine, attempts=2)
    item.probe.side_effect = lambda data: item.finding(data, "unresolved")
    assert item.manager.run_ticket(item.t2).disposition == "waiting"
    assert _rows(postgres_engine, item.case) == item.before
    item.probe.side_effect = item.finding
    assert item.manager.run_ticket(item.t2).disposition == "closed"
    audit = _audit(postgres_engine, item)
    assert len(audit["step_runs"]) == 2
    assert sorted(row["value_json"]["disposition"] for row in audit["job_outputs"]) == ["applied", "unresolved"]


def test_block_replaced_during_probe_cannot_be_released(postgres_engine):
    item = _setup(postgres_engine)
    replacement = uuid4()

    def replace(data):
        with Session(postgres_engine) as session, session.begin():
            ticket = session.get(Ticket, item.case.ticket_id, with_for_update={"nowait": True})
            ticket.execution_block = {**ticket.execution_block, "id": str(replacement), "policy": "manual"}
        return item.finding(data)

    item.probe.side_effect = replace
    assert item.manager.run_ticket(item.t2).disposition == "closed"
    rows = _rows(postgres_engine, item.case)
    assert rows["tickets"][0]["execution_block"]["id"] == str(replacement)
    assert rows["states"] == item.before["states"]
    assert rows["job_attempts"] == item.before["job_attempts"]
    assert not rows["job_outputs"]


def test_only_capable_worker_can_claim_investigation(postgres_engine):
    item = _setup(postgres_engine)
    handlers = HandlerRegistry()
    probe = Mock()
    handlers.register(item.case.workflow.steps[0].handler, Mock(), reconciliation_handler=probe)
    handlers.register("other", Mock(), reconciliation_handler=Mock(), verify_evidence=Mock())
    other = JobFlowManager(lambda: Session(postgres_engine), handlers, worker_id="other",
                           config=WorkerConfig(openai_api_key=""))
    assert TicketFlowManager(other).run_ticket(item.t2).disposition == "no_work"
    assert not _audit(postgres_engine, item)["job_attempts"]
    probe.assert_not_called()
    assert item.manager.run_ticket(item.t2).disposition == "closed"


@pytest.mark.parametrize("problem", ["lease", "rollback", "conflict"])
def test_lease_loss_or_failed_commit_cannot_partially_apply(postgres_engine, monkeypatch, problem):
    item = _setup(postgres_engine)
    if problem == "lease":
        def expire(data, finding):
            with Session(postgres_engine) as session, session.begin():
                attempt = session.get(JobAttempt, _audit(postgres_engine, item)["job_attempts"][0]["id"])
                attempt.lease_expires_at = session.scalar(select(func.clock_timestamp()))
            return True
        item.verify.side_effect = expire
    elif problem == "rollback":
        def fail(*_):
            raise RuntimeError("simulated crash before block clearance")
        monkeypatch.setattr(ExecutionBlockRepository, "clear_execution_block", fail)
    else:
        with Session(postgres_engine) as session, session.begin():
            session.add(JobOutput(job_id=item.case.job_id, produced_by_step_run_id=item.started.step_run_id,
                                  key="validation_result", type="value", value_json={"valid": False}))
        item.before = _rows(postgres_engine, item.case)
    with pytest.raises((RuntimeError, ValueError), match="lease|simulated crash|Conflicting output"):
        item.manager.run_ticket(item.t2)
    assert _rows(postgres_engine, item.case) == item.before
    assert not _audit(postgres_engine, item)["job_outputs"]
    # Ensure later polling tests can clean up this synthetic interruption.
    with Session(postgres_engine) as session, session.begin():
        attempt = session.get(JobAttempt, _audit(postgres_engine, item)["job_attempts"][0]["id"])
        attempt.lease_expires_at = session.scalar(select(func.clock_timestamp()))
    with Session(postgres_engine) as session, session.begin():
        candidate = RecoveryCandidate(item.t2, "expired_attempt",
                                      job_attempt_id=_audit(postgres_engine, item)["job_attempts"][0]["id"])
        assert _service(session).recover_candidate(candidate) == "manual"


def test_reuses_matching_output_and_rechecks_saved_proof_before_claim(postgres_engine):
    item = _setup(postgres_engine)
    with Session(postgres_engine) as session, session.begin():
        output_id = uuid4()
        session.add(JobOutput(id=output_id, job_id=item.case.job_id, produced_by_step_run_id=item.started.step_run_id,
                              key="validation_result", type="value", value_json={"valid": True}))
    assert item.manager.run_ticket(item.t2).disposition == "closed"
    output, = _rows(postgres_engine, item.case)["job_outputs"]
    assert output["id"] == output_id
    candidate = item.jobs.discover_ticket(item.case.ticket_id)
    assert candidate.action == "execute"
    with Session(postgres_engine) as session, session.begin():
        audit = session.get(JobOutput, _audit(postgres_engine, item)["job_outputs"][0]["id"])
        audit.value_json = {**audit.value_json, "disposition": "unverified"}
    assert item.jobs.discover_ticket(item.case.ticket_id) is None
    with pytest.raises(ValueError, match="Missing verified reconciliation evidence"):
        item.jobs.run_job(**candidate.job)
    item.first.assert_not_called()
    item.second.assert_not_called()


def test_automatic_probe_budget_and_delay_survive_polling(postgres_engine):
    item = _setup(postgres_engine, attempts=2, interval=300)
    item.probe.side_effect = TimeoutError("unavailable")
    assert item.manager.run_ticket(item.t2).disposition == "waiting"
    assert item.manager.run_ticket(item.t2).disposition == "no_work"
    audit, = _audit(postgres_engine, item)["job_outputs"]
    assert audit["value_json"]["disposition"] == "probe_failed"
    assert audit["value_json"]["not_before"] is not None
    assert _rows(postgres_engine, item.case) == item.before
