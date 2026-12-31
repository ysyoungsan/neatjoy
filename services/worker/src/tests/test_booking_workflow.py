"""Confirmed bookings through the real prepare_quote Workflow on disposable PostgreSQL."""

import os
from copy import deepcopy
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend_core.db.models import Approval, Job, JobContext, Quote, Ticket
from backend_core.repositories.context_item import ContextItemRepository
from backend_core.repositories.step_input import StepInputRepository
from backend_core.schemas.booking import BookingDraft, BookingRequest
from backend_core.services.approval_service import ApprovalService
from backend_core.services.booking_service import BookingService
from flows.job_flow import JobFlow
from handlers.registration import HandlerRegistryFactory
from services.input_registration import InputResolverFactory

from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_booking_draft import draft_data
from .test_booking_rules import _prepare_quote
from .test_generate_quote import _execution
from .test_input_registration import _context, _customer_property, readers
from .test_job_attempt_integration import _assert_rejected, _claim, _end
from .test_job_resumption import _discover, _next, _resume, _start
from .test_owner_review import _reserve
from .test_pricing_rules import pricing_data
from .test_request_quote_approval import _decide, _resume_decision
from .test_service_rules import catalogue
from .test_ticket import _configure, _initialise


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1", reason="Requires disposable PostgreSQL",
)


def _publish(session, data, version=1):
    repository = ContextItemRepository(session)
    return repository.publish_booking_rules({
        key: repository.create_draft(key=key, version=version, content_json=content)
        for key, content in data.items()
    })


def _prepare(session, data, draft, *, postcode="2000"):
    case, request = _configure(session, count=1, workflow=_prepare_quote())
    link = _customer_property(session, case.suffix, postcode=postcode)
    configuration = _publish(session, data)
    args = dict(
        customer_id=link.customer_id, customer_property_id=link.id, draft=BookingDraft.model_validate(draft),
        ticket_type_key=request["ticket_type_key"], request_key=request["request_key"],
    )
    return case, args, configuration


def _confirm(session, data, draft, **options):
    case, args, _ = _prepare(session, data, draft, **options)
    ticket = BookingService(session).confirm_booking(**args)
    return _initialise(session, replace(case, ticket_id=ticket.id))


def _run(session, readers, case):
    assert _discover(session, case) is not None
    with session.begin():
        claim = _claim(session, case)
    result = JobFlow(execution=_execution(readers, claim)).kickoff()
    with session.begin():
        _end(session, case, result.state_version)
    return result


def test_confirmation_pins_all_rules_before_first_claim_and_replays_after_publication(
    db_session, readers, booking_configuration, draft_data,
):
    draft_data["assessment"]["bathrooms"][0]["answers"]["buildup"] = "light"
    with db_session.begin():
        case, args, original = _prepare(db_session, booking_configuration, draft_data)
        ticket = BookingService(db_session).confirm_booking(**args)
        case = replace(case, ticket_id=ticket.id)
        request = BookingRequest.model_validate(ticket.request_json)
        assert request.configuration.model_dump() == original.item_ids
        assert db_session.scalar(select(Job).where(Job.ticket_id == ticket.id)) is None

    with db_session.begin():
        booking_configuration["service_rules"]["service_area"]["postcodes"] = ["2001"]
        booking_configuration["assessment_rules"]["factors"][2]["review_on"].append("light")
        booking_configuration["pricing_rules"]["plans"][0]["bathroom_pricing"]["hourly_rate_minor"] = 12000
        revised = _publish(db_session, booking_configuration, version=2)
        service = BookingService(db_session)
        assert service.confirm_booking(**args).id == case.ticket_id
        changed = args["draft"].model_copy(update={"access_notes": "Different request"})
        with pytest.raises(ValueError, match="different Ticket request"):
            service.confirm_booking(**(args | {"draft": changed}))
        later = service.confirm_booking(**(args | {"request_key": args["request_key"] + ":later"}))
        assert BookingRequest.model_validate(later.request_json).configuration.model_dump() == revised.item_ids
        case = _initialise(db_session, case)

    waiting = _run(db_session, readers, case)
    assert waiting.status == "waiting" and waiting.job.steps[0].outcome == "valid"
    with db_session.begin():
        items = StepInputRepository(db_session).context_items(waiting.job.job_context_id)
        assert {item.key: item.id for item in items} == original.item_ids
        quote = db_session.scalars(select(Quote).where(Quote.ticket_id == case.ticket_id)).one()
        assert (quote.status, quote.total_minor, quote.currency) == ("offered", 10400, "AUD")
        assert quote.scope_json == {
            "service": "bathroom_cleaning", "frequency": "one_off", "bathroom_count": 2,
            "estimated_duration_minutes": 105, "inclusions": ["Mirrors"], "exclusions": ["Restoration"],
        }
    response = _decide(db_session, readers, case, "approved")
    _resume_decision(db_session, readers, case, waiting.state_version, response, "approved")


def test_pending_quotes_page_through_distinct_bookings(db_session, readers, booking_configuration, draft_data):
    draft_data["assessment"]["bathrooms"][0]["answers"]["buildup"] = "light"
    with db_session.begin():
        case, args, _ = _prepare(db_session, booking_configuration, draft_data)
        service = BookingService(db_session)
        first = service.confirm_booking(**args)
        second = service.confirm_booking(**(args | {"request_key": args["request_key"] + ":later"}))
        cases = [_initialise(db_session, replace(_next(case), ticket_id=ticket.id)) for ticket in (first, second)]
    for booking in cases:
        assert _run(db_session, readers, booking).status == "waiting"

    approvals = ApprovalService(readers)
    page = approvals.pending_quotes(customer_id=args["customer_id"], limit=1, offset=0)
    assert page.next_offset == 1 and page.quotes[0].ticket_id == cases[0].ticket_id
    last = approvals.pending_quotes(customer_id=args["customer_id"], limit=1, offset=page.next_offset)
    assert last.next_offset is None and last.quotes[0].ticket_id == cases[1].ticket_id
    both = approvals.pending_quotes(customer_id=args["customer_id"], limit=2, offset=0)
    assert both.quotes == page.quotes + last.quotes


@pytest.mark.parametrize("buildup, decision, status", [
    ("heavy", "approved", "waiting"), ("heavy", "declined", "completed"), ("unsure", "approved", "failed"),
])
def test_owner_review_precedes_pricing_and_never_invents_a_rate(
    db_session, readers, booking_configuration, draft_data, buildup, decision, status,
):
    draft_data["assessment"]["bathrooms"][0]["answers"]["buildup"] = buildup
    with db_session.begin():
        case = _confirm(db_session, booking_configuration, draft_data)
    waiting = _run(db_session, readers, case)
    assert waiting.status == "waiting" and waiting.job.steps[1].status == "waiting"
    with db_session.begin():
        assert db_session.scalar(select(Quote).where(Quote.ticket_id == case.ticket_id)) is None
        pricing = booking_configuration["pricing_rules"]
        pricing["plans"][0]["workload"]["minute_adjustments"]["buildup"]["unsure"] = 10
        pricing["plans"][0]["bathroom_pricing"]["hourly_rate_minor"] = 9900
        _publish(db_session, {"pricing_rules": pricing}, version=2)
    _, claim = _reserve(db_session, readers, case, waiting.state_version, decision)
    result = JobFlow(execution=_execution(readers, claim)).kickoff()
    assert result.status == status
    assert result.job.job_context_id == waiting.job.job_context_id
    with db_session.begin():
        quote = db_session.scalar(select(Quote).where(Quote.ticket_id == case.ticket_id))
        if status == "waiting":
            assert quote.status == "offered" and quote.total_minor == 12800
            assert result.job.steps[3].status == "waiting"
        else:
            assert quote is None
            if decision == "declined":
                assert result.job.outcome == "declined"
            else:
                assert result.job.steps[2].status == "failed"


def test_unsupported_location_takes_precedence_over_review(db_session, readers, booking_configuration, draft_data):
    with db_session.begin():
        case = _confirm(db_session, booking_configuration, draft_data, postcode="2001")
    result = _run(db_session, readers, case)
    assert result.job.outcome == "declined" and result.job.steps[0].outcome == "unsupported_service"
    with db_session.begin():
        assert db_session.scalar(select(Approval).where(Approval.ticket_id == case.ticket_id)) is None
        assert db_session.scalar(select(Quote).where(Quote.ticket_id == case.ticket_id)) is None


def test_service_can_require_owner_review_without_an_assessment_flag(
    db_session, readers, booking_configuration, draft_data,
):
    draft_data["assessment"]["bathrooms"][0]["answers"]["buildup"] = "light"
    booking_configuration["service_rules"]["services"][0]["eligibility"]["owner_review_required"] = True
    with db_session.begin():
        case = _confirm(db_session, booking_configuration, draft_data)
    result = _run(db_session, readers, case)
    assert result.job.steps[0].outcome == "owner_review_required"
    assert result.job.steps[1].status == "waiting"


def test_resume_rejects_a_changed_reference_even_with_identical_rule_content(
    db_session, readers, booking_configuration, draft_data,
):
    draft_data["assessment"]["bathrooms"][0]["answers"]["buildup"] = "light"
    with db_session.begin():
        case = _confirm(db_session, booking_configuration, draft_data)
    waiting = _run(db_session, readers, case)
    response = _decide(db_session, readers, case, "approved")
    assert _discover(db_session, case)["wait_response_id"] == response
    with db_session.begin():
        replacement = _publish(db_session, {"pricing_rules": booking_configuration["pricing_rules"]}, version=2)
        ticket = db_session.get(Ticket, case.ticket_id)
        ids = {key: str(value) for key, value in replacement.item_ids.items()}
        ticket.request_json = ticket.request_json | {"configuration": ids}
    assert _discover(db_session, case) is None
    _assert_rejected(
        db_session, case,
        lambda: _resume(db_session, _next(case), case.attempt_id, waiting.state_version, response),
        "Job context",
    )


def test_confirmation_requires_ownership_and_complete_answers(db_session, booking_configuration, draft_data):
    with db_session.begin():
        _, args, _ = _prepare(db_session, booking_configuration, draft_data)
        service = BookingService(db_session)
        with pytest.raises(PermissionError):
            service.confirm_booking(**(args | {"customer_id": uuid4()}))
        args["draft"].assessment.bathrooms[0].answers.pop("buildup")
        with pytest.raises(ValueError, match="Incomplete"):
            service.confirm_booking(**args)
        assert db_session.scalar(select(Ticket).where(Ticket.request_key == args["request_key"])) is None


@pytest.mark.parametrize("problem", ["absent", "missing", "wrong_key", "invalid"])
def test_discovery_and_claim_never_replace_broken_references_with_active_rules(
    db_session, booking_configuration, draft_data, problem,
):
    with db_session.begin():
        case = _confirm(db_session, booking_configuration, draft_data)
        ticket = db_session.get(Ticket, case.ticket_id)
        data = ticket.request_json.copy()
        ids = data.pop("configuration").copy()
        if problem != "absent":
            if problem == "wrong_key":
                ids["service_rules"], ids["pricing_rules"] = ids["pricing_rules"], ids["service_rules"]
            else:
                ids["pricing_rules"] = "broken" if problem == "invalid" else str(uuid4())
            data["configuration"] = ids
        ticket.request_json = data
    assert _discover(db_session, case) is None
    _assert_rejected(db_session, case, lambda: _claim(db_session, case), "Job context")
    with db_session.begin():
        assert db_session.scalar(select(JobContext).where(JobContext.job_id == case.job_id)) is None


def test_fixed_rate_draft_is_retry_safe_and_checks_all_pinned_inputs(
    db_session, readers, booking_configuration, draft_data,
):
    booking_configuration["service_rules"]["services"][0]["pricing_plan"] = "flat"
    draft_data["assessment"]["bathrooms"][0]["answers"]["buildup"] = "light"
    with db_session.begin():
        case = _confirm(db_session, booking_configuration, draft_data)
        claim = _claim(db_session, case)
    valid = _execution(readers, claim).execute(case.workflow.steps[0], claim.state_version)
    with db_session.begin():
        started = _start(db_session, case, valid.state_version, 2)
    context = _context(case, started)
    resolvers = InputResolverFactory(readers).build()
    inputs = {item.key: resolvers[item.source](item.key, context) for item in case.workflow.steps[2].inputs}
    generate = HandlerRegistryFactory(readers).build().resolve("generate_quote")
    for key in booking_configuration:
        changed = deepcopy(inputs[key])
        if key == "service_rules":
            changed["service_area"]["postcodes"] = ["2001"]
        elif key == "assessment_rules":
            changed["factors"][0]["label"] = "Different"
        else:
            changed["plans"][1]["rates"][1]["total_minor"] = 2
        assert generate(inputs | {key: changed}, context.identity).status == "failed"
    with db_session.begin():
        assert db_session.scalar(select(Quote).where(Quote.ticket_id == case.ticket_id)) is None
    result = generate(inputs, context.identity)
    assert result.status == "completed" and generate(inputs, context.identity) == result
    with db_session.begin():
        quote = db_session.scalars(select(Quote).where(Quote.ticket_id == case.ticket_id)).one()
        assert quote.total_minor == 15000 and quote.scope_json["estimated_duration_minutes"] == 115
