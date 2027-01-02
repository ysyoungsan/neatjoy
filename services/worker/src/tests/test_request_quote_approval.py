"""Quote approval waits, decisions and interrupted requests on disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from functools import partial
from threading import Barrier
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from backend_core.config import MessagingConfig
from backend_core.db.models import Approval, Customer, CustomerProperty, Quote, Ticket
from backend_core.schemas.workflow import StepResult
from backend_core.services.approval_service import ApprovalResult, ApprovalService
from flows.job_flow import JobFlow
from handlers.registration import HandlerRegistryFactory
from services.input_registration import InputResolverFactory
from services.job_recovery import JobRecoveryService

from .disposable_postgres import DISPOSABLE_QUEUE_TESTS
from .test_booking_request import booking_request
from .test_booking_rules import _booking_case
from .test_generate_quote import _execution
from .test_input_registration import _context, readers
from .test_job_attempt_integration import _end, _expire_lease, _snapshot
from .test_job_resumption import _discover, _finish, _next, _quote, _resume, _start
from .test_step_retry_recovery import _recover
from .test_ticket import _ticket_events


pytestmark = DISPOSABLE_QUEUE_TESTS


def _start_owner_review(session, sessions, request):
    with session.begin():
        case, claim = _booking_case(session, request, approval=True)
    validated = _execution(sessions, claim).execute(case.workflow.steps[0], claim.state_version)
    with session.begin():
        started = _start(session, case, validated.state_version, 1)
    return case, started, _context(case, started).identity, {"booking_request": request}


def _start_approval(session, sessions, request):
    with session.begin():
        case, claim = _booking_case(session, request, approval=True)
    execution = _execution(sessions, claim)
    valid = execution.execute(case.workflow.steps[0], claim.state_version)
    draft = execution.execute(case.workflow.steps[2], valid.state_version)
    with session.begin():
        started = _start(session, case, draft.state_version, 3)
    context = _context(case, started)
    resolve = InputResolverFactory(sessions).build()
    inputs = {"quote": resolve["output"]("quote", context), "customer": resolve["database"]("customer", context)}
    return case, started, context.identity, inputs


@pytest.fixture
def started_approval(db_session, readers, booking_request):
    return _start_approval(db_session, readers, booking_request)


def _wait_for_approval(session, readers, request):
    with session.begin():
        case, claim = _booking_case(session, request, approval=True)
    waiting = JobFlow(execution=_execution(readers, claim)).kickoff()
    assert waiting.status == "waiting"
    with session.begin():
        _end(session, case, waiting.state_version)
    return case, waiting


def _decision_args(session, case, *, role="customer"):
    with session.begin():
        row = session.execute(
            select(Approval.id, Approval.target_id, CustomerProperty.customer_id)
            .join_from(Approval, Ticket).join_from(Ticket, CustomerProperty)
            .where(Approval.ticket_id == case.ticket_id, Approval.decision_maker == role)
        ).one()
    args = dict(ticket_id=case.ticket_id, approval_id=row.id)
    if role == "owner":
        return dict(**args, owner_id=uuid4(), verify_owner=Mock(return_value=True))
    return dict(**args, customer_id=row.customer_id, quote_id=row.target_id)


def _decide(session, readers, case, decision, *, role="customer"):
    args = _decision_args(session, case, role=role)
    service = ApprovalService(readers)
    record = service.record_owner_decision if role == "owner" else service.record_quote_decision
    result = record(**args, decision=decision)
    assert result == ApprovalResult(args["approval_id"], decision)
    return result.id


def _resume_decision(session, readers, case, version, approval_id, decision):
    supports_retry = HandlerRegistryFactory(readers).build().supports_retry
    found = _discover(session, case, supports_retry=supports_retry)
    assert found["wait_response_id"] == approval_id
    resumed = _next(case)
    with session.begin():
        claim = _resume(session, resumed, case.attempt_id, version, approval_id, supports_retry=supports_retry)
    result = JobFlow(execution=_execution(readers, claim)).kickoff()
    assert result.status == "completed" and result.job.steps[3].outcome == decision
    assert result.job.outcome == ("declined" if decision == "declined" else None)
    with session.begin():
        _end(session, resumed, result.state_version)
        quote = session.scalars(select(Quote).where(Quote.ticket_id == case.ticket_id)).one()
        assert quote.status == ("accepted" if decision == "approved" else "declined")
    saved = _snapshot(session, case)
    assert len(saved["job_outputs"]) == len(claim.state_data.outputs)
    assert saved["states"][-1]["data"]["outputs"]["approval"] == str(claim.state_data.outputs["approval"])
    assert _discover(session, case) is None


@pytest.mark.parametrize("decision", ["approved", "declined"])
def test_booking_waits_then_resumes_once_with_the_selected_approval(db_session, readers, booking_request, decision):
    case, waiting = _wait_for_approval(db_session, readers, booking_request)
    with db_session.begin():
        quote = db_session.scalars(select(Quote).where(Quote.ticket_id == case.ticket_id)).one()
        row = db_session.scalars(select(Approval).where(Approval.ticket_id == case.ticket_id)).one()
        assert quote.status == "offered"
        assert (row.target_type, row.target_id, row.decision_maker) == ("Quote", quote.id, "customer")
        assert row.requested_by_step_run_id == waiting.job.steps[3].step_run_id
        assert row.decision == "pending" and row.decided_at is None and row.expires_at is None
    assert _discover(db_session, case) is None
    approval_id = _decide(db_session, readers, case, decision)
    _resume_decision(db_session, readers, case, waiting.state_version, approval_id, decision)
    # A client retry after the Worker has applied the decision cannot reopen the Job.
    assert _decide(db_session, readers, case, decision) == approval_id
    assert _discover(db_session, case) is None


@pytest.mark.parametrize("interrupted,early", [(False, True), (True, True), (True, False)])
def test_quote_decision_before_or_after_wait_commit(db_session, readers, started_approval, interrupted, early):
    case, started, identity, inputs = started_approval
    registry = HandlerRegistryFactory(readers).build()
    handler = registry.resolve("request_quote_approval")
    first = handler(inputs, identity)
    assert first.status == "waiting" and registry.supports_retry("request_quote_approval")
    assert handler(inputs, identity) == first
    approval_id = UUID(first.outputs["approval"]["id"])
    assert first.outputs == {"approval": {"entity": "Approval", "id": str(approval_id)}}
    if early:
        assert _decide(db_session, readers, case, "approved") == approval_id
    if interrupted:
        with db_session.begin():
            _expire_lease(db_session, case)
        recovery = JobRecoveryService(
            db_session, JobFlow().determine_eligible_step, supports_retry=registry.supports_retry,
        )
        _recover(db_session, recovery, case, started)
        previous = case.attempt_id
        case = _next(case)
        with db_session.begin():
            claim = _resume(
                db_session, case, previous, started.state_version + 1, supports_retry=registry.supports_retry,
            )
        waiting = JobFlow(execution=_execution(readers, claim)).kickoff()
        assert waiting.status == "waiting"
    else:
        with db_session.begin():
            waiting = _finish(db_session, case, started, first)
    with db_session.begin():
        _end(db_session, case, waiting.state_version)
        row = db_session.scalars(select(Approval).where(Approval.ticket_id == case.ticket_id)).one()
        assert row.id == approval_id and row.requested_by_step_run_id == started.step_run_id
    if not early:
        assert _discover(db_session, case, supports_retry=registry.supports_retry) is None
        assert _decide(db_session, readers, case, "approved") == approval_id
    _resume_decision(db_session, readers, case, waiting.state_version, approval_id, "approved")
    with db_session.begin():
        event, = _ticket_events(db_session, case.ticket_id)
        assert event["message_type"] == "approval_request" and event["approval_id"] == str(approval_id)


def test_crash_after_accepting_quote_reuses_the_same_decision(db_session, readers, booking_request):
    case, waiting = _wait_for_approval(db_session, readers, booking_request)
    approval_id = _decide(db_session, readers, case, "approved")
    resumed = _next(case)
    with db_session.begin():
        claim = _resume(db_session, resumed, case.attempt_id, waiting.state_version, approval_id)
        started = _start(db_session, resumed, claim.state_version, 3)
    context = _context(resumed, started, approval_id)
    resolve = InputResolverFactory(readers).build()
    inputs = {i.key: resolve[i.source](i.key, context) for i in case.workflow.steps[3].inputs}
    registry = HandlerRegistryFactory(readers).build()
    result = registry.resolve("request_quote_approval")(inputs, context.identity)
    assert result.outcome == "approved"
    with db_session.begin():
        assert db_session.get(Quote, inputs["quote"].id).status == "accepted"
        _expire_lease(db_session, resumed)
    recovery = JobRecoveryService(
        db_session, JobFlow().determine_eligible_step, supports_retry=registry.supports_retry,
    )
    _recover(db_session, recovery, resumed, started)
    _resume_decision(db_session, readers, resumed, started.state_version + 1, approval_id, "approved")


@pytest.mark.parametrize("problem", ["owner", "late", "new_revision"])
def test_stale_or_unrelated_decision_cannot_accept_the_quote(db_session, readers, booking_request, problem):
    case, waiting = _wait_for_approval(db_session, readers, booking_request)
    approval_id = _decide(db_session, readers, case, "approved")
    with db_session.begin():
        request = db_session.get(Approval, approval_id)
        quote_id = request.target_id
        if problem == "owner":
            request.decision_maker = "owner"
        elif problem == "late":
            request.expires_at = request.decided_at
        else:
            claim = _resume(db_session, _next(case), case.attempt_id, waiting.state_version, approval_id)
            _quote(db_session, case, revision=2)
    if problem == "new_revision":
        # The Quote changed between reserving the decision and running the handler.
        assert JobFlow(execution=_execution(readers, claim)).kickoff().status == "failed"
    else:
        assert _discover(db_session, case) is None
    with db_session.begin():
        assert db_session.get(Quote, quote_id).status == "offered"


@pytest.mark.parametrize("problem", ["customer", "quote", "operation", "lease", "expired", "revision", "approval"])
def test_invalid_request_never_offers_a_draft(db_session, readers, started_approval, problem):
    case, _, identity, inputs = started_approval
    quote_id = inputs["quote"].id
    with db_session.begin():
        if problem == "customer":
            inputs["customer"] = Customer(id=uuid4(), auth_user_id=uuid4())
        elif problem == "quote":
            inputs["quote"] = Quote(id=uuid4())
        elif problem == "operation":
            identity = replace(identity, operation_key="another-step")
        elif problem == "lease":
            _expire_lease(db_session, case)
        elif problem == "expired":
            now = db_session.scalar(select(func.clock_timestamp()))
            db_session.get(Quote, quote_id).expires_at = now - timedelta(seconds=1)
        elif problem == "revision":
            _quote(db_session, case, revision=2)
        else:
            inputs["approval"] = Approval(id=uuid4())
    handler = HandlerRegistryFactory(readers).build().resolve("request_quote_approval")
    assert handler(inputs, identity) == StepResult(status="failed")
    with db_session.begin():
        assert db_session.get(Quote, quote_id).status == "draft"
        assert db_session.scalar(select(Approval).where(Approval.ticket_id == case.ticket_id)) is None


def test_failed_event_rolls_back_quote_offer_and_request(db_session, readers, started_approval):
    case, _, identity, inputs = started_approval
    registry = HandlerRegistryFactory(readers, messaging=MessagingConfig(events_queue="missing_events")).build()
    quote_id = inputs["quote"].id
    with pytest.raises(ProgrammingError):
        registry.resolve("request_quote_approval")(inputs, identity)
    with db_session.begin():
        assert db_session.get(Quote, quote_id).status == "draft"
        assert db_session.scalar(select(Approval).where(Approval.ticket_id == case.ticket_id)) is None
        assert _ticket_events(db_session, case.ticket_id) == []


@pytest.mark.parametrize("handler_key, output", [
    ("request_quote_approval", "approval"),
    ("request_owner_approval", "owner_approval"),
])
def test_concurrent_requests_issue_one_approval(fresh_postgres_engine, booking_request, handler_key, output):
    sessions = partial(Session, fresh_postgres_engine)
    with sessions() as session:
        if handler_key == "request_owner_approval":
            flagged = booking_request | {"condition_flags": ["unsure"]}
            case, _, identity, inputs = _start_owner_review(session, sessions, flagged)
        else:
            case, _, identity, inputs = _start_approval(session, sessions, booking_request)
    handler = HandlerRegistryFactory(sessions).build().resolve(handler_key)
    ready = Barrier(2, timeout=10)

    def request():
        ready.wait()
        return handler(inputs, identity)

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(request) for _ in range(2)]
        first, second = [call.result() for call in calls]
    assert first == second and first.status == "waiting"
    with sessions() as session:
        row = session.scalars(select(Approval).where(Approval.ticket_id == case.ticket_id)).one()
        assert row.id == UUID(first.outputs[output]["id"])
        requests = [event for event in _ticket_events(session, case.ticket_id)
                    if event["message_type"] == "approval_request"]
        assert requests == [{
            "schema_version": 1, "message_type": "approval_request",
            "ticket_id": str(case.ticket_id), "approval_id": str(row.id),
        }]
