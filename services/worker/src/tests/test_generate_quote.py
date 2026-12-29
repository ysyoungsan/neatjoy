"""Initial Quote creation, reference publication and retries on isolated PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend_core.db.models import Quote
from backend_core.repositories.step_input import StepInputRepository
from backend_core.schemas.workflow import StepResult
from executors.step_executor import StepExecutor
from flows.job_flow import JobFlow
from handlers.registration import HandlerRegistryFactory
from services.input_registration import InputResolverFactory
from services.job_recovery import JobRecoveryService
from services.step_execution import StepExecutionService

from .test_booking_request import booking_request
from .test_booking_rules import DEEP, _booking_case
from .test_input_registration import _context, readers
from .test_job_attempt_integration import _expire_lease, _snapshot
from .test_job_resumption import _next, _quote, _resume, _start
from .test_step_retry_recovery import _recover


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1",
    reason="Booking policy tests require disposable PostgreSQL",
)


def _execution(factory, claim):
    executor = StepExecutor(HandlerRegistryFactory(factory).build(), InputResolverFactory(factory).build())
    return StepExecutionService(factory, claim, executor, assert_healthy=lambda: None)


@pytest.mark.parametrize("change, amount, duration", [
    ({"access_notes": "Private", "preferred_time": "morning"}, 14900, 120),
    ({"service": DEEP, "bathroom_count": 3}, 34900, None),
])
def test_job_flow_publishes_only_a_reference_to_the_priced_draft(
    db_session, readers, booking_request, change, amount, duration,
):
    request = booking_request | change
    with db_session.begin():
        case, claim = _booking_case(db_session, request)
    result = JobFlow(execution=_execution(readers, claim)).kickoff()
    assert result.status == "completed"
    saved = _snapshot(db_session, case)
    output, = saved["job_outputs"]
    assert saved["states"][-1]["data"]["outputs"] == {"quote": str(output["id"])}
    assert output["type"] == "reference"
    with db_session.begin():
        draft = db_session.scalars(select(Quote).where(Quote.ticket_id == case.ticket_id)).one()
        assert output["value_json"] == {"entity": "Quote", "id": str(draft.id)}
        assert StepInputRepository(db_session).output_reference(case.ticket_id, "Quote", draft.id) is draft
        assert StepInputRepository(db_session).output_reference(uuid4(), "Quote", draft.id) is None
        assert (draft.revision, draft.status, draft.currency, draft.total_minor) == (1, "draft", "AUD", amount)
        assert draft.terms_json == {} and draft.expires_at is None and draft.supersedes_quote_id is None
        scope = {key: request[key] for key in ("frequency", "service", "bathroom_count", "condition_flags")}
        if duration is not None:
            scope["estimated_duration_minutes"] = duration
        assert draft.scope_json == scope


def _start_quote(db_session, readers, booking_request):
    with db_session.begin():
        case, claim = _booking_case(db_session, booking_request)
    valid = _execution(readers, claim).execute(case.workflow.steps[0], claim.state_version)
    with db_session.begin():
        started = _start(db_session, case, valid.state_version, 2)
    context = _context(case, started)
    resolvers = InputResolverFactory(readers).build()
    inputs = {item.key: resolvers[item.source](item.key, context) for item in case.workflow.steps[2].inputs}
    return case, started, context.identity, inputs


@pytest.fixture
def started_quote(db_session, readers, booking_request):
    return _start_quote(db_session, readers, booking_request)


def test_concurrent_generation_commits_one_draft(fresh_postgres_engine, booking_request):
    sessions = partial(Session, fresh_postgres_engine)
    with sessions() as session:
        case, _, identity, inputs = _start_quote(session, sessions, booking_request)
    handler = HandlerRegistryFactory(sessions).build().resolve("generate_quote")
    ready = Barrier(2, timeout=10)

    def generate():
        ready.wait()
        return handler(inputs, identity)

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(generate) for _ in range(2)]
        first, second = [call.result() for call in calls]
    assert first == second and first.status == "completed"
    with sessions() as session:
        quote = session.scalars(select(Quote).where(Quote.ticket_id == case.ticket_id)).one()
        assert str(quote.id) == first.outputs["quote"]["id"]


def test_recovery_reuses_draft_after_commit_before_output(db_session, readers, started_quote):
    case, started, identity, inputs = started_quote
    registry = HandlerRegistryFactory(readers).build()
    handler = registry.resolve("generate_quote")
    first = handler(inputs, identity)
    assert first.status == "completed" and registry.supports_retry("generate_quote")
    assert handler(inputs, identity) == first
    assert not _snapshot(db_session, case)["job_outputs"]
    with db_session.begin():
        _expire_lease(db_session, case)
    recovery = JobRecoveryService(
        db_session, JobFlow().determine_eligible_step, supports_retry=registry.supports_retry,
    )
    _recover(db_session, recovery, case, started)
    assert handler(inputs, identity).status == "failed"
    with db_session.begin():
        claim = _resume(db_session, _next(case), case.attempt_id, started.state_version + 1,
                        supports_retry=registry.supports_retry)
    result = JobFlow(execution=_execution(readers, claim)).kickoff()
    assert result.status == "completed"
    output, = _snapshot(db_session, case)["job_outputs"]
    assert output["value_json"] == first.outputs["quote"]
    assert output["produced_by_step_run_id"] != started.step_run_id
    with db_session.begin():
        quote_id = db_session.scalars(select(Quote.id).where(Quote.ticket_id == case.ticket_id)).one()
        assert str(quote_id) == output["value_json"]["id"]


@pytest.mark.parametrize("problem", [
    "malformed", "no_rate", "changed_price", "changed_request", "wrong_ticket", "wrong_operation", "expired",
])
def test_invalid_or_stale_generation_writes_nothing(db_session, readers, started_quote, problem):
    case, _, identity, inputs = started_quote
    if problem == "malformed":
        inputs["pricing_rules"] = {}
    elif problem == "no_rate":
        inputs["pricing_rules"]["rates"] = inputs["pricing_rules"]["rates"][:1]
    elif problem == "changed_price":
        for rate in inputs["pricing_rules"]["rates"]:
            rate["total_minor"] = 1
    elif problem == "changed_request":
        inputs["booking_request"]["bathroom_count"] = 1
    elif problem == "wrong_ticket":
        identity = replace(identity, ticket_id=uuid4())
    elif problem == "wrong_operation":
        identity = replace(identity, operation_key="some-other-operation")
    else:
        with db_session.begin():
            _expire_lease(db_session, case)
    assert HandlerRegistryFactory(readers).build().resolve("generate_quote")(inputs, identity) == StepResult(status="failed")
    with db_session.begin():
        assert db_session.scalar(select(Quote).where(Quote.ticket_id == case.ticket_id)) is None


def test_never_reprices_or_replaces_an_existing_offer(db_session, readers, started_quote):
    case, _, identity, inputs = started_quote
    with db_session.begin():
        offered = _quote(db_session, case)
        original_id = offered.id
    assert HandlerRegistryFactory(readers).build().resolve("generate_quote")(inputs, identity).status == "failed"
    with db_session.begin():
        unchanged = db_session.scalars(select(Quote).where(Quote.ticket_id == case.ticket_id)).one()
        assert (unchanged.id, unchanged.status, unchanged.total_minor) == (original_id, "offered", 12500)
