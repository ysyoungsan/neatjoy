"""Manual booking assessment and customer consent on migrated disposable PostgreSQL."""

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from backend_core.db.models import Approval, Quote, Ticket
from backend_core.schemas.errors import ErrorData
from flows.job_flow import JobFlow
from handlers.registration import HandlerRegistryFactory
from services.job_recovery import JobRecoveryService

from .test_booking_request import booking_request
from .test_generate_quote import _execution
from .test_input_registration import readers
from .test_job_attempt_integration import _end, _expire_lease, _snapshot
from .test_job_resumption import _discover, _next, _resume
from .test_request_quote_approval import _decide, _resume_decision, _start_owner_review, _wait_for_approval
from .test_step_retry_recovery import _recover


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1",
    reason="Booking policy tests require disposable PostgreSQL",
)


@pytest.fixture
def flagged(booking_request):
    return booking_request | {"condition_flags": ["heavy_buildup"]}


def _wait(session, readers, request):
    case, waiting = _wait_for_approval(session, readers, request)
    assert waiting.job.steps[1].status == "waiting"
    with session.begin():
        owner = session.scalars(select(Approval).where(Approval.ticket_id == case.ticket_id)).one()
        assert (owner.decision_maker, owner.decision) == ("owner", "pending")
        assert (owner.target_type, owner.target_id) == ("Ticket", case.ticket_id)
        assert owner.requested_by_step_run_id == waiting.job.steps[1].step_run_id
        assert session.scalar(select(Quote).where(Quote.ticket_id == case.ticket_id)) is None
    assert _discover(session, case) is None
    return case, waiting.state_version


def _reserve(session, readers, case, version, decision):
    response = _decide(session, readers, case, decision, role="owner")
    assert _discover(session, case)["wait_response_id"] == response
    resumed = _next(case)
    with session.begin():
        claim = _resume(session, resumed, case.attempt_id, version, response)
    return resumed, claim


def test_owner_can_allow_pricing_but_customer_must_still_accept(db_session, readers, flagged):
    case, version = _wait(db_session, readers, flagged)
    resumed, claim = _reserve(db_session, readers, case, version, "approved")
    result = JobFlow(execution=_execution(readers, claim)).kickoff()
    assert result.status == "waiting" and result.job.steps[1].outcome == "approved"
    with db_session.begin():
        _end(db_session, resumed, result.state_version)
        quote = db_session.scalars(select(Quote).where(Quote.ticket_id == case.ticket_id)).one()
        assert quote.status == "offered" and quote.total_minor == 14900
        assert quote.scope_json["condition_flags"] == flagged["condition_flags"]
    saved = _snapshot(db_session, case)
    outputs = saved["states"][-1]["data"]["outputs"]
    assert outputs["owner_approval"] == str(claim.state_data.outputs["owner_approval"])
    assert set(outputs) == {"owner_approval", "quote", "approval"} and len(saved["job_outputs"]) == 3
    assert _discover(db_session, resumed) is None
    customer_approval_id = _decide(db_session, readers, resumed, "approved")
    assert customer_approval_id != claim.wait_response_id
    _resume_decision(db_session, readers, resumed, result.state_version, customer_approval_id, "approved")


@pytest.mark.parametrize("change, decision", [
    ({"condition_flags": ["unsure"]}, "declined"),
    ({"service": "shower_only"}, "approved"),
    ({"bathroom_count": 4}, "approved"),
])
def test_decline_or_missing_pinned_rate_never_issues_a_quote(db_session, readers, booking_request, change, decision):
    case, version = _wait(db_session, readers, booking_request | change)
    resumed, claim = _reserve(db_session, readers, case, version, decision)
    result = JobFlow(execution=_execution(readers, claim)).kickoff()
    error = None
    if decision == "declined":
        assert result.status == "completed" and result.job.outcome == "declined"
        assert result.job.steps[2].status == "idle"
    else:
        assert result.status == "failed" and result.job.steps[2].status == "failed"
        error = ErrorData(code="step_failed", message="A Step reported failure.")
    with db_session.begin():
        _end(db_session, resumed, result.state_version, error)
        assert db_session.scalar(select(Quote).where(Quote.ticket_id == case.ticket_id)) is None
        owner = db_session.scalars(select(Approval).where(Approval.ticket_id == case.ticket_id)).one()
        assert owner.decision_maker == "owner" and owner.decision == decision


@pytest.mark.parametrize("problem", ["customer", "wrong_ticket", "expired", "changed_request", "changed_link"])
def test_stale_or_unrelated_approval_cannot_resume(db_session, readers, flagged, problem):
    case, _ = _wait(db_session, readers, flagged)
    response = _decide(db_session, readers, case, "approved", role="owner")
    with db_session.begin():
        owner = db_session.get(Approval, response)
        if problem == "customer":
            owner.decision_maker = "customer"
        elif problem == "wrong_ticket":
            owner.target_id = uuid4()
        elif problem == "expired":
            owner.expires_at = owner.decided_at
        elif problem == "changed_request":
            db_session.get(Ticket, case.ticket_id).request_json = flagged | {"bathroom_count": 1}
        else:
            db_session.get(Ticket, case.ticket_id).customer_property_id = None
    assert _discover(db_session, case) is None


def test_quote_rechecks_owner_decision_under_lock(db_session, readers, flagged):
    case, version = _wait(db_session, readers, flagged)
    _, claim = _reserve(db_session, readers, case, version, "approved")
    execution = _execution(readers, claim)
    done = execution.execute(case.workflow.steps[1], claim.state_version)
    with db_session.begin():
        db_session.get(Approval, claim.wait_response_id).decision = "declined"
    result = execution.execute(case.workflow.steps[2], done.state_version)
    assert result.state_data.jobs[0].status == "failed"
    with db_session.begin():
        assert db_session.scalar(select(Quote).where(Quote.ticket_id == case.ticket_id)) is None


@pytest.mark.parametrize("early", [True, False])
def test_retry_reuses_owner_request_for_decision_before_or_after_recovery(db_session, readers, flagged, early):
    case, started, identity, inputs = _start_owner_review(db_session, readers, flagged)
    registry = HandlerRegistryFactory(readers).build()
    handler = registry.resolve("request_owner_approval")
    request = handler(inputs, identity)
    assert request.status == "waiting" and handler(inputs, identity) == request
    response = UUID(request.outputs["owner_approval"]["id"])
    assert request.outputs == {"owner_approval": {"entity": "Approval", "id": str(response)}}
    if early:
        assert _decide(db_session, readers, case, "declined", role="owner") == response
    with db_session.begin():
        _expire_lease(db_session, case)
    recovery = JobRecoveryService(
        db_session, JobFlow().determine_eligible_step, supports_retry=registry.supports_retry,
    )
    _recover(db_session, recovery, case, started)
    retry = _next(case)
    with db_session.begin():
        claim = _resume(db_session, retry, case.attempt_id, started.state_version + 1,
                        supports_retry=registry.supports_retry)
    waiting = JobFlow(execution=_execution(readers, claim)).kickoff()
    assert waiting.status == "waiting"
    with db_session.begin():
        _end(db_session, retry, waiting.state_version)
        owner = db_session.scalars(select(Approval).where(Approval.ticket_id == case.ticket_id)).one()
        assert owner.id == response and owner.requested_by_step_run_id == started.step_run_id
    if not early:
        assert _discover(db_session, retry) is None
        assert _decide(db_session, readers, retry, "declined", role="owner") == response
    assert _discover(db_session, retry)["wait_response_id"] == response
