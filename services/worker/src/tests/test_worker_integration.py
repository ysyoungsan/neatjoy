"""Exercise the polling loop with independent sessions on disposable PostgreSQL."""
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Barrier
from time import monotonic
from unittest.mock import ANY, Mock, call
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from backend_core.db.models.context_item import ContextItem
from backend_core.db.models.input_request import InputRequest
from backend_core.db.models.step_run import StepRun
from backend_core.repositories.pgmq import PgmqRepository
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.queue_message import TicketCreated
from backend_core.schemas.reconciliation import ReconciliationResult
from backend_core.schemas.recovery import RecoveryConfig
from backend_core.schemas.workflow import StepInput, StepResult
from backend_core.services.ticket_service import TicketService
from config import RecoveryBudgetConfig, WorkerConfig
from handlers import registration
from handlers.registry import HandlerRegistry
from managers.job_flow_manager import JobFlowManager
from services.job_recovery import JobRecoveryService

from .disposable_postgres import DISPOSABLE_QUEUE_TESTS
from .test_job_attempt_integration import (
    _claim, _end, _expire_lease, _finish_steps, _new_claim_case, _read_execution_rows,
    _seed_ticket, _seed_unclaimed_job, _validation_result,
)
from .test_job_resumption import _finish, _start
from .test_reconciliation_ticket import _configure, _investigation
from .test_recovery_discovery import _discover
from .test_step_retry_recovery import _make_due, _recover, _service


pytestmark = DISPOSABLE_QUEUE_TESTS

WORKER_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def build(monkeypatch, postgres_engine, queue_config):
    monkeypatch.syspath_prepend(str(WORKER_ROOT))
    from src.app import WorkerFactory

    def create(handlers=None, *, recovery_budget=RecoveryBudgetConfig(), **kwargs):
        config = WorkerConfig(
            openai_api_key="", poll_batch_size=3, recovery_budget=recovery_budget, messaging=queue_config,
        )
        return WorkerFactory(postgres_engine, config, handlers=handlers, **kwargs).build()

    return create


def _seed(engine, *, two_jobs=False, wait=False, initialised=True, recovery=None, inputs=()):
    # Each polling test can dispatch only its own synthetic Workflow.
    case = _new_claim_case(two_jobs=two_jobs)
    first, second = case.workflow.steps
    first.handler = f"validate_{case.suffix}"
    second.handler = f"quote_{case.suffix}"
    second.inputs = list(inputs)
    if recovery is not None:
        case.workflow.schema_version = 3
        first.recovery = recovery
    if wait:
        first.type = "input_request"
        first.inputs = [StepInput(key="answer", source="input_request", required=False)]
    with Session(engine) as session, session.begin():
        if initialised:
            _seed_unclaimed_job(session, case)
        else:
            _seed_ticket(session, case)
    return case


def _rows(engine, case):
    with Session(engine) as session, session.begin():
        return _read_execution_rows(session, case.ticket_id)


def _publish_rules(engine, key, version):
    with Session(engine) as session, session.begin():
        session.execute(update(ContextItem).where(ContextItem.key == key).values(is_active=False))
        session.add(ContextItem(key=key, version=version, kind="rule", content_json={"version": version}, is_active=True))


def _registry(case, first, second, *, retry_safe=False):
    handlers = HandlerRegistry()
    handlers.register(case.workflow.steps[0].handler, first, retry_safe=retry_safe)
    handlers.register(case.workflow.steps[1].handler, second)
    return handlers


def test_one_sweep_initialises_runs_both_jobs_and_closes_once(postgres_engine, build):
    case = _seed(postgres_engine, two_jobs=True, initialised=False)
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    worker = build(_registry(case, first, second))

    assert worker.poll_once()
    done = _rows(postgres_engine, case)
    initial = done["states"][0]["data"]
    assert initial["ticket"]["status"] == "open"
    assert [job["status"] for job in initial["jobs"]] == ["idle", "idle"]
    assert {str(a["job_id"]) for a in done["job_attempts"]} == {job["id"] for job in initial["jobs"]}
    assert all(a["status"] == "completed" and a["ended_at"] is not None for a in done["job_attempts"])
    closed = done["states"][-1]["data"]["ticket"]
    assert closed["status"] == "closed" and closed["closure_reason"] == "completed"
    assert worker.poll_once()
    assert _rows(postgres_engine, case) == done
    assert first.call_count == second.call_count == 2


@pytest.mark.parametrize("outcome", ["declined", "failed"])
def test_first_job_stops_the_ticket_and_only_decline_closes_it(postgres_engine, build, outcome):
    case = _seed(postgres_engine, two_jobs=True)
    declined = outcome == "declined"
    first = Mock(return_value=_validation_result(declined=True) if declined else StepResult(status="failed"))
    second = Mock()
    assert build(_registry(case, first, second)).poll_once() is declined
    rows = _rows(postgres_engine, case)
    state = rows["states"][-1]["data"]
    assert state["ticket"]["status"] == ("closed" if declined else "in_progress")
    assert state["ticket"].get("closure_reason") == ("declined" if declined else None)
    assert state["jobs"][1]["status"] == "idle"
    assert len(rows["job_attempts"]) == 1
    first.assert_called_once_with({}, ANY)
    second.assert_not_called()


def test_later_sweep_resumes_only_after_response(postgres_engine, build):
    key = f"pricing_{uuid4().hex}"
    _publish_rules(postgres_engine, key, 1)
    case = _seed(postgres_engine, wait=True, inputs=[StepInput(key=key, source="context")])
    first = Mock(side_effect=[StepResult(status="waiting"), _validation_result()])
    second = Mock(return_value=StepResult(status="completed"))

    worker = build(_registry(case, first, second))
    assert worker.poll_once()
    waiting = _rows(postgres_engine, case)
    assert waiting["job_attempts"][0]["status"] == "yielded"
    assert worker.poll_once()
    assert _rows(postgres_engine, case) == waiting

    # The second Step has not read its input yet. A fresh Worker must still use version 1.
    _publish_rules(postgres_engine, key, 2)
    worker = build(_registry(case, first, second))
    with Session(postgres_engine) as session, session.begin():
        session.add(InputRequest(
            step_run_id=waiting["step_runs"][0]["id"], question="Access?", status="responded",
            response_json={"answer": "Yes"}, responded_at=session.scalar(select(func.clock_timestamp())),
        ))
    assert worker.poll_once()
    assert first.call_args_list == [call({}, ANY), call({"answer": "Yes"}, ANY)]
    original, resumed = (invocation.args[1] for invocation in first.call_args_list)
    assert original.step_run_id == waiting["step_runs"][0]["id"]
    assert resumed.step_run_id != original.step_run_id
    assert resumed.job_attempt_id != original.job_attempt_id
    assert resumed.operation_key == original.operation_key
    second.assert_called_once_with({key: {"version": 1}}, ANY)
    rows = _rows(postgres_engine, case)
    assert rows["states"][-1]["data"]["ticket"]["status"] == "closed"
    attempts = rows["job_attempts"]
    assert sorted((a["attempt_no"], a["status"]) for a in attempts) == [(1, "yielded"), (2, "completed")]


def test_registration_binds_a_shared_service_with_fresh_sessions(postgres_engine, build, monkeypatch):
    case = _seed(postgres_engine)
    first, second = case.workflow.steps
    sessions = []

    def run(inputs, identity, *, read_run):
        assert inputs == {}
        assert read_run(identity.step_run_id) == identity.operation_key
        return _validation_result() if identity.step_key == first.key else StepResult(status="completed")

    def registrations(factory):
        def read_run(run_id):
            with factory.session_factory() as session:
                sessions.append(session)
                return session.get(StepRun, run_id).operation_key

        return tuple(
            registration.HandlerRegistration(key=step.handler, handler=partial(run, read_run=read_run))
            for step in (first, second)
        )

    monkeypatch.setattr(registration.HandlerRegistryFactory, "registrations", registrations)
    worker = build()
    assert not sessions
    assert worker.poll_once()
    assert worker.poll_once()
    assert len(sessions) == 2 and sessions[0] is not sessions[1]
    assert all(not session.in_transaction() for session in sessions)
    assert _rows(postgres_engine, case)["states"][-1]["data"]["ticket"]["status"] == "closed"


def test_polling_provisions_default_inputs_with_one_override(postgres_engine, build):
    key = f"rules_{uuid4().hex}"
    _publish_rules(postgres_engine, key, 3)
    case = _seed(postgres_engine, inputs=[
        StepInput(key="booking_request", source="ticket"),
        StepInput(key="validation_result", source="output"),
        StepInput(key="ticket_progress", source="state"),
        StepInput(key="property", source="database", required=False),
        StepInput(key=key, source="context"),
    ])
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    ticket = Mock(return_value={"bathrooms": 3})
    worker = build(_registry(case, first, second), input_resolvers={"ticket": ticket})
    assert worker.poll_once()
    ticket.assert_called_once()
    second.assert_called_once_with({
        "booking_request": {"bathrooms": 3},
        "validation_result": {"valid": True},
        "ticket_progress": case.initial_state.ticket.model_dump(mode="json"),
        key: {"version": 3},
    }, ANY)
    assert _rows(postgres_engine, case)["states"][-1]["data"]["ticket"]["status"] == "closed"


def test_resumes_after_repair_without_a_handler_for_a_completed_step(postgres_engine, build):
    case = _seed(postgres_engine)
    with Session(postgres_engine) as session, session.begin():
        _claim(session, case)
        _finish(session, case, _start(session, case, 2), _validation_result())
        _expire_lease(session, case)

    second = Mock(return_value=StepResult(status="completed"))
    handlers = HandlerRegistry()
    handlers.register(case.workflow.steps[1].handler, second)
    assert build(handlers).poll_once()
    second.assert_called_once_with({}, ANY)
    rows = _rows(postgres_engine, case)
    assert rows["states"][-1]["data"]["ticket"]["status"] == "closed"
    assert len(rows["step_runs"]) == 2
    original = next(a for a in rows["job_attempts"] if a["id"] == case.attempt_id)
    assert original["recovery_json"]["resolution"] == "expired_ownership_released"
    assert sorted((a["attempt_no"], a["status"]) for a in rows["job_attempts"]) == [
        (1, "failed"), (2, "completed"),
    ]


@pytest.mark.parametrize("missing", ["later_handler", "resolver", "input_key"])
def test_poll_does_not_claim_unsupported_work(postgres_engine, build, missing, monkeypatch):
    inputs = [StepInput(key="unknown", source="ticket")] if missing == "input_key" else []
    case = _seed(postgres_engine, wait=missing == "resolver", inputs=inputs)
    if missing == "resolver":
        monkeypatch.setattr("services.input_registration.InputResolverFactory.build", lambda *_: {})
    handlers = HandlerRegistry()
    first = Mock(return_value=_validation_result())
    handlers.register(case.workflow.steps[0].handler, first)
    if missing != "later_handler":
        handlers.register(case.workflow.steps[1].handler, Mock(return_value=StepResult(status="completed")))
    before = _rows(postgres_engine, case)
    assert build(handlers).poll_once()
    first.assert_not_called()
    assert _rows(postgres_engine, case) == before


def test_stop_from_handler_drains_attempt_before_exit(postgres_engine, build):
    case = _seed(postgres_engine, two_jobs=True)

    def request_stop(inputs, identity):
        worker.stop()
        return _validation_result()

    second = Mock(return_value=StepResult(status="completed"))
    worker = build(_registry(case, request_stop, second))
    assert worker.poll_once()
    second.assert_called_once_with({}, ANY)
    rows = _rows(postgres_engine, case)
    attempt, = rows["job_attempts"]
    assert attempt["status"] == "completed" and attempt["ended_at"] is not None
    assert rows["states"][-1]["data"]["jobs"][1]["status"] == "idle"
    first = Mock(return_value=_validation_result())
    assert build(_registry(case, first, second)).poll_once()
    first.assert_called_once_with({}, ANY)
    assert second.call_count == 2
    assert _rows(postgres_engine, case)["states"][-1]["data"]["ticket"]["status"] == "closed"


def _interrupt_step(engine, case):
    with Session(engine) as session, session.begin():
        _claim(session, case)
        started = _start(session, case, 2)
        _expire_lease(session, case)
    return started


def test_poll_defers_retry_until_due_then_executes_once(postgres_engine, build):
    case = _seed(postgres_engine, recovery=RecoveryConfig(policy="retry", max_retries=1, retry_delay_seconds=300))
    started = _interrupt_step(postgres_engine, case)
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    worker = build(_registry(case, first, second, retry_safe=True))

    assert worker.poll_once()
    held = _rows(postgres_engine, case)
    block = ExecutionBlock.model_validate(held["tickets"][0]["execution_block"])
    assert block.policy == "retry" and block.source_step_run_id == started.step_run_id
    assert held["job_attempts"][0]["recovery_json"] is None
    assert worker.poll_once()
    assert _rows(postgres_engine, case) == held
    first.assert_not_called()
    with Session(postgres_engine) as session:
        _make_due(session, case, block)
    assert worker.poll_once()
    done = _rows(postgres_engine, case)
    assert done["tickets"][0]["execution_block"] is None
    assert done["states"][-1]["data"]["ticket"]["status"] == "closed"
    original = next(a for a in done["job_attempts"] if a["id"] == case.attempt_id)
    assert original["recovery_json"]["source_step_run_id"] == str(started.step_run_id)
    assert sorted(r["status"] for r in done["step_runs"] if r["operation_key"] == started.operation_key) == [
        "completed", "failed",
    ]
    assert worker.poll_once()
    first.assert_called_once_with({}, ANY)
    second.assert_called_once_with({}, ANY)


@pytest.mark.parametrize("policy", ["retry", "manual", "reconcile"])
def test_poll_keeps_unresolved_steps_blocked(postgres_engine, build, policy):
    case = _seed(postgres_engine, recovery=RecoveryConfig(policy=policy, max_retries=int(policy == "retry")))
    started = _interrupt_step(postgres_engine, case)
    first, second = Mock(), Mock()
    worker = build(_registry(case, first, second), recovery_budget=RecoveryBudgetConfig(reconciliation_max_attempts=0))
    assert not worker.poll_once()
    held = _rows(postgres_engine, case)
    block = ExecutionBlock.model_validate(held["tickets"][0]["execution_block"])
    assert block.policy == "manual" and block.source_step_run_id == started.step_run_id
    assert held["job_attempts"][0]["recovery_json"] is None
    assert held["states"][-1]["version"] == started.state_version
    assert worker.poll_once()
    assert _rows(postgres_engine, case) == held
    first.assert_not_called()
    second.assert_not_called()


def _race_requests(engine, case, started):
    with Session(engine) as session:
        service = _service(session)
        _recover(session, service, case, started)
        with session.begin():
            candidate = _discover(session, case)
            block = service.assess(case.ticket_id).block
    ready = Barrier(2, timeout=15)

    def request(initiator):
        with Session(engine) as session, session.begin():
            ready.wait()
            if initiator == "owner":
                return TicketService(session).create_reconciliation_ticket(
                    ticket_id=case.ticket_id, block_id=block.id,
                    initiated_by="owner", owner_id=uuid4(), verify_owner=lambda *_: True,
                ).id
            assert _service(session).recover_candidate(candidate) == "requested"
            return _investigation(session, block).id

    with ThreadPoolExecutor(max_workers=2) as pool:
        system_ticket, owner_ticket = pool.map(request, ["system", "owner"])
    assert system_ticket == owner_ticket


@pytest.mark.parametrize("race", [False, True], ids=["same_sweep", "concurrent_owner"])
def test_poll_runs_only_the_reconciliation_ticket(postgres_engine, build, race):
    case = _seed(postgres_engine, recovery=RecoveryConfig(policy="reconcile"))
    started = _interrupt_step(postgres_engine, case)
    with Session(postgres_engine) as session, session.begin():
        _configure(session)
    if race:
        _race_requests(postgres_engine, case, started)

    first, second = Mock(), Mock()
    handlers = HandlerRegistry()
    investigate = Mock(side_effect=lambda data: ReconciliationResult(
        source_step_run_id=data["source_step_run_id"],
        reconciliation_step_run_id=data["reconciliation_step_run_id"], outcome="unresolved",
    ))
    handlers.register(case.workflow.steps[0].handler, first, reconciliation_handler=investigate,
                      verify_evidence=lambda *_: False)
    handlers.register(case.workflow.steps[1].handler, second)
    worker = build(handlers, recovery_budget=RecoveryBudgetConfig(reconciliation_max_attempts=1))
    assert worker.poll_once()
    held = _rows(postgres_engine, case)
    block = ExecutionBlock.model_validate(held["tickets"][0]["execution_block"])
    assert block.policy == "reconcile" and block.source_step_run_id == started.step_run_id
    assert held["job_attempts"][0]["recovery_json"] is None
    assert held["states"][-1]["version"] == started.state_version
    with Session(postgres_engine) as session:
        ticket = _investigation(session, block)
        rows = _read_execution_rows(session, ticket.id)
        assert rows["states"][0]["version"] == 1
        assert rows["states"][-1]["data"]["jobs"][0]["status"] == "waiting"
        assert len(rows["job_attempts"]) == len(rows["step_runs"]) == 1
        assert rows["step_runs"][0]["id"] != started.step_run_id
        assert investigate.call_args.args[0]["reconciliation_ticket_id"] == ticket.id
        assert _discover(session, case) is None
    assert worker.poll_once()
    assert _rows(postgres_engine, case) == held
    investigate.assert_called_once()
    first.assert_not_called()
    second.assert_not_called()


def test_recovery_rolls_back_one_ticket_and_continues_the_sweep(postgres_engine, build, monkeypatch, caplog):
    interrupted, other = _seed(postgres_engine), _seed(postgres_engine)
    with Session(postgres_engine) as session, session.begin():
        for case in (interrupted, other):
            _claim(session, case)
            _expire_lease(session, case)
    before = _rows(postgres_engine, interrupted)
    first, second = Mock(return_value=_validation_result()), Mock(return_value=StepResult(status="completed"))
    worker = build(_registry(other, first, second))
    recover = JobRecoveryService.recover_candidate

    def fail_after_flush(service, candidate):
        outcome = recover(service, candidate)
        if candidate.ticket_id == interrupted.ticket_id:
            raise RuntimeError("private failure details")
        return outcome

    with monkeypatch.context() as patch:
        patch.setattr(JobRecoveryService, "recover_candidate", fail_after_flush)
        assert not worker.poll_once()
    assert _rows(postgres_engine, interrupted) == before
    assert _rows(postgres_engine, other)["states"][-1]["data"]["ticket"]["status"] == "closed"
    assert "private failure details" not in caplog.text
    assert worker.poll_once()
    assert _rows(postgres_engine, interrupted)["job_attempts"][0]["status"] == "failed"


@pytest.mark.parametrize("source", ["new", "interrupted", "duplicate_messages"])
def test_two_workers_discover_same_job_and_only_one_dispatches(
    postgres_engine, build, monkeypatch, queue_config, source,
):
    retry = source == "interrupted"
    policy = RecoveryConfig(policy="retry", max_retries=1) if retry else None
    key = f"rules_{uuid4().hex}"
    _publish_rules(postgres_engine, key, 1)
    case = _seed(postgres_engine, recovery=policy, inputs=[StepInput(key=key, source="context")])
    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    handlers = _registry(case, first, second, retry_safe=True)
    if source == "duplicate_messages":
        with Session(postgres_engine) as session, session.begin():
            repo = PgmqRepository(session, queue_config)
            message = TicketCreated(schema_version=1, message_type="ticket_created", ticket_id=case.ticket_id)
            for _ in range(2):
                repo.send(queue_config.execution_queue, message)
    if retry:
        _interrupt_step(postgres_engine, case)
        _publish_rules(postgres_engine, key, 2)
        discovered = Barrier(2, timeout=15)
        recover = JobRecoveryService.recover_candidate

        def race_recovery(service, candidate):
            if candidate.ticket_id == case.ticket_id:
                discovered.wait()
            return recover(service, candidate)

        monkeypatch.setattr(JobRecoveryService, "recover_candidate", race_recovery)
    ready = Barrier(2, timeout=15)
    run = JobFlowManager.run_job

    def race_claim(manager, **candidate):
        ready.wait()
        return run(manager, **candidate)

    monkeypatch.setattr(JobFlowManager, "run_job", race_claim)
    workers = [build(handlers), build(handlers)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        if source == "duplicate_messages":
            assert list(pool.map(lambda worker: worker._drain_queue(monotonic() + 30), workers)) == [True, True]
        else:
            assert list(pool.map(lambda worker: worker.poll_once(), workers)) == [True, True]
    first.assert_called_once_with({}, ANY)
    second.assert_called_once_with({key: {"version": 1}}, ANY)
    rows = _rows(postgres_engine, case)
    contexts = [s["data"]["jobs"][0]["job_context_id"] for s in rows["states"]]
    assert contexts[0] is None and contexts[1] is not None
    assert set(contexts[1:]) == {contexts[1]}
    attempts = sorted(rows["job_attempts"], key=lambda a: a["attempt_no"])
    assert [a["status"] for a in attempts] == (["failed", "completed"] if retry else ["completed"])
    assert len(rows["step_runs"]) == (3 if retry else 2)
    assert rows["states"][-1]["data"]["ticket"]["status"] == "closed"


def test_once_initialises_and_closes_pending_tickets_without_matching_handlers(fresh_postgres_engine, monkeypatch):
    # The real CLI scans every Ticket, including any synthetic Jobs left by other tests.
    postgres_engine = fresh_postgres_engine
    new = _seed(postgres_engine, initialised=False)
    case = _seed(postgres_engine)
    before = _rows(postgres_engine, case)
    pending = _seed(postgres_engine)
    expired = _seed(postgres_engine)
    with Session(postgres_engine) as session:
        with session.begin():
            _claim(session, pending)
        result, _ = _finish_steps(session, pending, 2)
        with session.begin():
            _end(session, pending, result.state_version)
            _claim(session, expired)
        _finish_steps(session, expired, 2)
        with session.begin():
            _expire_lease(session, expired)
    released = _rows(postgres_engine, pending)

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("DATABASE_URL", postgres_engine.url.render_as_string(hide_password=False))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    process = subprocess.run(
        [sys.executable, "-B", "-m", "src.app", "--once"], cwd=WORKER_ROOT,
        encoding="utf-8", capture_output=True, timeout=45,
    )
    assert process.returncode == 0, process.stderr
    assert "No business handlers registered" not in process.stderr
    assert postgres_engine.url.password not in process.stderr + process.stdout
    assert _rows(postgres_engine, case) == before
    initialised = _rows(postgres_engine, new)
    state, = initialised["states"]
    assert state["data"]["ticket"]["status"] == "open"
    assert not initialised["job_attempts"]
    closed = _rows(postgres_engine, pending)
    assert closed["states"][-1]["data"]["ticket"]["status"] == "closed"
    assert closed["job_attempts"] == released["job_attempts"]
    assert closed["step_runs"] == released["step_runs"]
    repaired = _rows(postgres_engine, expired)
    assert repaired["states"][-1]["data"]["ticket"]["status"] == "closed"
    attempt, = repaired["job_attempts"]
    assert attempt["status"] == "failed"
    assert attempt["recovery_json"]["resolution"] == "expired_ownership_released"
