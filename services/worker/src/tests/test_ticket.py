"""Shared Ticket operations, using the same PostgreSQL role as Flask and the Worker."""

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from unittest.mock import Mock
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from backend_core.config import MessagingConfig
from backend_core.db.models.job import Job
from backend_core.db.models.state import State
from backend_core.db.models.ticket import Ticket
from backend_core.db.models.ticket_type import TicketType
from backend_core.db.models.workflow import Workflow
from backend_core.repositories.execution_block import ExecutionBlockRepository
from backend_core.repositories.job_discovery import JobDiscoveryRepository
from backend_core.repositories.ticket import TicketRepository
from backend_core.schemas.state import StateData
from backend_core.schemas.workflow import StepResult
from backend_core.services.ticket_service import TicketService
from flows.ticket_flow import TicketFlow
from managers.ticket_flow_manager import TicketFlowManager

from .test_job_attempt_integration import (
    _claim, _end, _finish_steps, _manual_block, _new_claim_case, _snapshot, _validation_result, unclaimed_job,
)
from .test_job_flow_manager_integration import _manager
from .test_job_resumption import _discover


pytestmark = pytest.mark.usefixtures("require_pgmq")
disposable = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1", reason="Requires disposable PostgreSQL",
)


def _execution_messages(session, ticket_id):
    """Inspect just this Ticket's stored messages without reserving other work."""
    return session.scalars(text("""
        SELECT message FROM pgmq.q_ticket_execution
        WHERE message->>'ticket_id' = :ticket_id ORDER BY msg_id
    """), {"ticket_id": str(ticket_id)}).all()


def _ticket_events(session, ticket_id):
    return session.scalars(text("""
        SELECT message FROM pgmq.q_ticket_events
        WHERE message->>'ticket_id' = :ticket_id ORDER BY msg_id
    """), {"ticket_id": str(ticket_id)}).all()


def _configure(session, count=2, *, workflow=None):
    case = _new_claim_case()
    if workflow is not None:
        case = replace(case, workflow=workflow)
    key = case.initial_state.ticket.type
    session.add(Workflow(
        id=case.workflow_id, key=key, name="Prepare quote", version=1, is_active=False,
        definition=case.workflow.model_dump(mode="json", exclude_none=True),
    ))
    session.add(TicketType(
        id=case.ticket_type_id, key=key, version=1, is_active=True, name="Booking",
        job_plan={"jobs": [
            {"name": f"Job {i}", "workflow_id": str(case.workflow_id)} for i in range(count)
        ]},
    ))
    session.flush()
    return case, dict(ticket_type_key=key, request_key=f"booking:{case.suffix}", request_json={"rooms": 1})


def _accept(session, count=2):
    case, request = _configure(session, count)
    ticket = TicketService(session).create_ticket(**request)
    return replace(case, ticket_id=ticket.id), request


def _initialise(session, case):
    state = TicketRepository(session).initialise_ticket(case.ticket_id)
    initial = StateData.model_validate(state.data)
    return replace(case, job_id=initial.jobs[0].id, initial_state=initial, state_id=state.id)


def _candidate(session, case):
    with session.begin():
        page = JobDiscoveryRepository(session).discover_tickets(
            limit=1, after_ticket_id=UUID(int=case.ticket_id.int - 1),
        )
        return next((item for item in page.candidates if item.ticket_id == case.ticket_id), None)


def test_create_only_persists_intent_and_pins_original_type(db_session):
    with db_session.begin():
        case, request = _accept(db_session)
        original = db_session.get(TicketType, case.ticket_type_id)
        original.is_active = False
        db_session.flush()
        assert not db_session.scalar(select(Job.id).where(Job.ticket_id == case.ticket_id))
        assert not db_session.scalar(select(State.id).where(State.ticket_id == case.ticket_id))
        service = TicketService(db_session)
        assert service.create_ticket(**request).id == case.ticket_id
        with pytest.raises(LookupError, match="Active TicketType"):
            service.create_ticket(**{**request, "request_key": "new:" + case.suffix})
        db_session.add(TicketType(
            key=original.key, version=2, name="Changed", is_active=True, job_plan={"jobs": []},
        ))
        db_session.flush()
        assert service.create_ticket(**request).ticket_type_id == original.id
        new = service.create_ticket(**{**request, "request_key": "new:" + case.suffix})
        assert new.ticket_type_id != original.id
        assert _initialise(db_session, case).initial_state.ticket.status == "open"


@pytest.mark.parametrize("change", [
    {"ticket_type_key": "other"}, {"request_json": {"rooms": True}},
    {"request_json": {"rooms": 3}}, {"customer_property_id": uuid4()},
    {"origin_conversation_id": uuid4()}, {"target_appointment_id": uuid4()},
])
def test_conflicting_replay_never_returns_other_ticket(db_session, change):
    with db_session.begin():
        _, request = _accept(db_session)
        with pytest.raises(ValueError, match="different Ticket request"):
            TicketService(db_session).create_ticket(**{**request, **change})


@pytest.mark.parametrize("change", [
    {"request_json": []}, {"request_json": {"bad": float("nan")}},
    {"request_key": " "}, {"request_key": "x" * 151}, {"ticket_type_key": "bad key"},
    {"execution_block": {}}, {"complaint_id": uuid4()}, {"feedback_id": uuid4()},
])
def test_reject_invalid_request_before_insert(db_session, change):
    with db_session.begin():
        _, request = _configure(db_session)
        with pytest.raises(ValueError):
            TicketService(db_session).create_ticket(**{**request, **change})
        assert not db_session.scalar(select(Ticket.id).where(Ticket.request_key == request["request_key"]))


def test_caller_can_roll_back_block_and_system_ticket_together(db_session, unclaimed_job):
    source = unclaimed_job.ticket_id
    with db_session.begin():
        _, request = _configure(db_session)
    with pytest.raises(RuntimeError, match="rollback"):
        with db_session.begin():
            block = _manual_block(db_session)
            ExecutionBlockRepository(db_session).set_execution_block(source, block)
            request.update(request_key=f"reconciliation:{block.id}",
                           request_json={"source_ticket_id": str(source), "execution_block_id": str(block.id)})
            ticket = TicketService(db_session).create_ticket(**request)
            ticket_id = ticket.id
            assert TicketService(db_session).create_ticket(**request).id == ticket.id
            assert len(_execution_messages(db_session, ticket_id)) == 1
            raise RuntimeError("rollback")
    with db_session.begin():
        assert db_session.get(Ticket, source).execution_block is None
        assert _execution_messages(db_session, ticket_id) == []
        assert not db_session.scalar(select(Ticket.id).where(Ticket.request_key == request["request_key"]))


@pytest.mark.parametrize("fault", ["empty", "name", "missing_workflow", "definition", "partial", "blocked"])
def test_initialisation_fails_without_partial_writes(db_session, fault):
    with db_session.begin():
        case, _ = _accept(db_session)
        kind = db_session.get(TicketType, case.ticket_type_id)
        if fault == "empty":
            kind.job_plan = {"jobs": []}
        elif fault == "name":
            kind.job_plan = {"jobs": [{"name": " ", "workflow_id": str(case.workflow_id)}]}
        elif fault == "missing_workflow":
            kind.job_plan = {"jobs": [{"name": "Missing", "workflow_id": str(uuid4())}]}
        elif fault == "definition":
            db_session.get(Workflow, case.workflow_id).definition = {"steps": []}
        elif fault == "partial":
            db_session.add(Job(ticket_id=case.ticket_id, workflow_id=case.workflow_id,
                               creation_key="plan:0", name="Orphan"))
        else:
            ExecutionBlockRepository(db_session).set_execution_block(case.ticket_id, _manual_block(db_session))
    with db_session.begin():
        with pytest.raises((LookupError, ValueError)):
            TicketRepository(db_session).initialise_ticket(case.ticket_id)
        db_session.flush()
        assert not db_session.scalar(select(State.id).where(State.ticket_id == case.ticket_id))
        assert len(db_session.scalars(select(Job.id).where(Job.ticket_id == case.ticket_id)).all()) == int(fault == "partial")


def test_missing_events_queue_rolls_back_initialisation(db_session):
    with db_session.begin():
        case, _ = _accept(db_session)
    with pytest.raises(ProgrammingError), db_session.begin():
        TicketRepository(db_session, messaging=MessagingConfig(events_queue="missing_events")).initialise_ticket(
            case.ticket_id,
        )
    with db_session.begin():
        assert db_session.scalar(select(Job).where(Job.ticket_id == case.ticket_id)) is None
        assert db_session.scalar(select(State).where(State.ticket_id == case.ticket_id)) is None
        assert _ticket_events(db_session, case.ticket_id) == []


@disposable
def test_initialisation_notifies_custom_channel_only_on_commit(postgres_engine):
    config = MessagingConfig(updated_channel="test_ticket_updates")
    with Session(postgres_engine) as session, session.begin():
        case, _ = _accept(session)
    url = postgres_engine.url.set(drivername="postgresql")
    with psycopg.connect(url.render_as_string(hide_password=False), autocommit=True) as listener:
        listener.execute("LISTEN test_ticket_updates")
        with Session(postgres_engine) as session:
            tickets = TicketRepository(session, messaging=config)
            with session.begin() as transaction:
                tickets.initialise_ticket(case.ticket_id)
                assert not list(listener.notifies(timeout=0.1))
                transaction.rollback()
            assert not list(listener.notifies(timeout=0.1))
            with session.begin():
                tickets.initialise_ticket(case.ticket_id)
            notice, = listener.notifies(timeout=3, stop_after=1)
            assert notice.channel == config.updated_channel and notice.payload == ""
            with session.begin():
                tickets.initialise_ticket(case.ticket_id)
                assert len(_ticket_events(session, case.ticket_id)) == 1
            assert not list(listener.notifies(timeout=0.1))


def test_first_claim_and_rollback_preserve_initial_snapshot(db_session):
    with db_session.begin():
        case, _ = _accept(db_session)
        assert _ticket_events(db_session, case.ticket_id) == []
    changed = {"schema_version": 1, "message_type": "ticket_status_changed", "ticket_id": str(case.ticket_id)}
    candidate = _candidate(db_session, case)
    assert candidate.action == "initialise" and candidate.expected_state_version is None
    with db_session.begin():
        case = _initialise(db_session, case)
        initial = case.initial_state
        assert initial.ticket.status == "open" and initial.outputs == {}
        assert [j.status for j in initial.jobs] == ["idle", "idle"]
        assert [s.key for s in initial.jobs[0].steps] == ["validate_request", "generate_quote"]
        assert all(s.status == "idle" and s.step_run_id is None for j in initial.jobs for s in j.steps)
        for i, job in enumerate(initial.jobs):
            row = db_session.get(Job, job.id)
            assert (row.name, row.workflow_id, row.creation_key) == (f"Job {i}", case.workflow_id, f"plan:{i}")
        assert TicketRepository(db_session).initialise_ticket(case.ticket_id).id == case.state_id
        assert _ticket_events(db_session, case.ticket_id) == [changed]
    before = _snapshot(db_session, case)
    assert before["job_attempts"] == before["step_runs"] == before["job_outputs"] == []
    candidate = _candidate(db_session, case)
    assert candidate.action == "execute" and candidate.expected_state_version == 1
    assert candidate.job == _discover(db_session, case)
    assert candidate.job["job_id"] == case.job_id
    with pytest.raises(RuntimeError, match="rollback"):
        with db_session.begin():
            _claim(db_session, case)
            assert _ticket_events(db_session, case.ticket_id) == [changed, changed]
            raise RuntimeError("rollback")
    assert _snapshot(db_session, case) == before
    with db_session.begin():
        assert _ticket_events(db_session, case.ticket_id) == [changed]
        claim = _claim(db_session, case)
        assert claim.state_version == 2
        assert claim.state_data.ticket.status == "in_progress"
        assert [job.status for job in claim.state_data.jobs] == ["running", "idle"]
        assert TicketRepository(db_session).initialise_ticket(case.ticket_id).version == 2
        assert _ticket_events(db_session, case.ticket_id) == [changed, changed]
    assert _snapshot(db_session, case)["states"][0] == before["states"][0]
    assert _candidate(db_session, case) is None


@pytest.mark.parametrize("reason", ["completed", "declined"])
def test_close_only_after_confirmed_release_and_only_once(db_session, reason):
    with db_session.begin():
        case, _ = _accept(db_session, count=2 if reason == "declined" else 1)
        case = _initialise(db_session, case)
        _claim(db_session, case)
    result, _ = _finish_steps(db_session, case, 2, stopping=reason)
    assert _candidate(db_session, case) is None
    repo = TicketRepository(db_session)
    args = dict(ticket_id=case.ticket_id, expected_state_version=result.state_version, closure_reason=reason)
    with db_session.begin():
        with pytest.raises(ValueError, match="unfinished JobAttempt"):
            repo.finalise_ticket(**args)
        _end(db_session, case, result.state_version)
    candidate = _candidate(db_session, case)
    assert candidate.action == "finalise" and candidate.closure_reason == reason
    assert candidate.expected_state_version == result.state_version and candidate.job is None
    with db_session.begin():
        with pytest.raises(ValueError, match="version mismatch"):
            repo.finalise_ticket(**{**args, "expected_state_version": 1})
        with pytest.raises(ValueError, match="conflicts"):
            repo.finalise_ticket(**{**args, "closure_reason": "cancelled"})
        closed = repo.finalise_ticket(**args)
        assert closed.version == result.state_version + 1
        assert closed.data["ticket"]["status"] == "closed"
        assert closed.data["ticket"]["closure_reason"] == reason
        assert repo.finalise_ticket(**args).id == closed.id
        events = _ticket_events(db_session, case.ticket_id)
        assert [event["message_type"] for event in events] == ["ticket_status_changed"] * 3
        with pytest.raises(ValueError, match="already closed"):
            repo.finalise_ticket(**{**args, "closure_reason": "cancelled"})
    assert _discover(db_session, case) is None
    assert _candidate(db_session, case) is None


@pytest.mark.parametrize("stop", ["open", "waiting", "failed"])
def test_no_automatic_closure_without_business_outcome(db_session, stop):
    with db_session.begin():
        case, _ = _accept(db_session)
        case = _initialise(db_session, case)
        if stop != "open":
            _claim(db_session, case)
    version = 1
    if stop != "open":
        result, error = _finish_steps(db_session, case, 2, stopping=stop)
        version = result.state_version
        with db_session.begin():
            _end(db_session, case, version, error)
    with db_session.begin():
        repo = TicketRepository(db_session)
        reason = "unable_to_complete" if stop == "failed" else "cancelled"
        args = dict(ticket_id=case.ticket_id, expected_state_version=version)
        with pytest.raises(ValueError, match="terminal outcome"):
            repo.finalise_ticket(**args, closure_reason="completed")
        with pytest.raises(ValueError, match="verified decision"):
            repo.finalise_ticket(**args, closure_reason=reason)
        closed = repo.finalise_ticket(**args, closure_reason=reason,
                                      verify_decision=lambda s, t, r: t == case.ticket_id and r == reason)
        assert closed.data["ticket"]["closure_reason"] == reason


def test_blocked_ticket_cannot_start_or_close(db_session):
    with db_session.begin():
        case, _ = _accept(db_session)
        case = _initialise(db_session, case)
        ExecutionBlockRepository(db_session).set_execution_block(case.ticket_id, _manual_block(db_session))
    assert _candidate(db_session, case) is None
    assert _discover(db_session, case) is None
    with db_session.begin():
        with pytest.raises(ValueError, match="blocked"):
            TicketRepository(db_session).finalise_ticket(
                case.ticket_id, expected_state_version=1, closure_reason="cancelled",
                verify_decision=lambda *_: True,
            )


def test_terminal_summary_without_evidence_cannot_close(db_session):
    with db_session.begin():
        case, _ = _accept(db_session, count=1)
        case = _initialise(db_session, case)
        data = case.initial_state.model_dump(mode="json")
        data["ticket"]["status"] = "in_progress"
        job = data["jobs"][0]
        job["status"] = "completed"
        job["steps"][0].update(status="completed", step_run_id=str(uuid4()), outcome="valid")
        job["steps"][1].update(status="completed", step_run_id=str(uuid4()))
        db_session.add(State(ticket_id=case.ticket_id, data=data, version=2))
    assert _candidate(db_session, case) is None
    with db_session.begin():
        with pytest.raises(ValueError, match="Missing JobAttempt"):
            TicketRepository(db_session).finalise_ticket(
                case.ticket_id, expected_state_version=2, closure_reason="completed",
            )


@disposable
def test_two_callers_create_initialise_and_close_once(postgres_engine):
    with Session(postgres_engine) as session, session.begin():
        _, request = _configure(session)

    def compete(operation):
        ready = Barrier(2, timeout=10)

        def run():
            with Session(postgres_engine) as session, session.begin():
                ready.wait()
                return operation(session).id

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run) for _ in range(2)]
            first, second = [future.result(timeout=15) for future in futures]
        assert first == second
        return first

    ticket_id = compete(lambda s: TicketService(s).create_ticket(**request))
    with Session(postgres_engine) as session:
        assert _execution_messages(session, ticket_id) == [
            {"schema_version": 1, "message_type": "ticket_created", "ticket_id": str(ticket_id)},
        ]
    compete(lambda s: TicketRepository(s).initialise_ticket(ticket_id))
    compete(lambda s: TicketRepository(s).finalise_ticket(
        ticket_id, expected_state_version=1, closure_reason="cancelled", verify_decision=lambda *_: True,
    ))
    with Session(postgres_engine) as session:
        assert session.scalar(select(func.count()).select_from(Job).where(Job.ticket_id == ticket_id)) == 2
        states = session.scalars(select(State).where(State.ticket_id == ticket_id).order_by(State.version)).all()
        assert [(s.version, s.data["ticket"]["status"]) for s in states] == [(1, "open"), (2, "closed")]
        assert [event["message_type"] for event in _ticket_events(session, ticket_id)] == ["ticket_status_changed"] * 2


@disposable
def test_two_jobs_from_creation_to_closure_across_fresh_sessions(postgres_engine):
    with Session(postgres_engine) as session, session.begin():
        case, _ = _accept(session)
    with Session(postgres_engine) as session, session.begin():
        case = _initialise(session, case)

    first = Mock(return_value=_validation_result())
    second = Mock(return_value=StepResult(status="completed"))
    manager = _manager(lambda: Session(postgres_engine), first, second)
    result = TicketFlow(case.ticket_id, manager).kickoff()
    assert result.disposition == "finalise" and result.closure_reason == "completed"
    assert result.ticket_id == case.ticket_id and result.state_version == 11

    # A restart in the gap before finalisation must only close the Ticket.
    assert TicketFlow(case.ticket_id, manager).kickoff() == result
    tickets = TicketFlowManager(manager)
    page = tickets.discover_tickets(limit=1, after_ticket_id=UUID(int=case.ticket_id.int - 1))
    candidate, = page.candidates
    assert candidate.action == "finalise" and candidate.ticket_id == case.ticket_id
    closed = tickets.run_ticket(candidate.ticket_id)
    assert (closed.disposition, closed.closure_reason, closed.state_version) == ("closed", "completed", 12)
    assert tickets.run_ticket(case.ticket_id).disposition == "no_work"
    with Session(postgres_engine) as session:
        rows = _snapshot(session, case)
        assert len(_ticket_events(session, case.ticket_id)) == 3
    assert first.call_count == second.call_count == 2
    assert len(rows["job_attempts"]) == 2 and len(rows["step_runs"]) == 4
    statuses = [row["data"]["ticket"]["status"] for row in rows["states"]]
    assert statuses == ["open"] + ["in_progress"] * 10 + ["closed"]
    assert [row["data"]["jobs"][1]["status"] for row in rows["states"][:6]] == ["idle"] * 6
