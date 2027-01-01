"""Run the actual booking seed and Worker against disposable PostgreSQL."""

import os
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from backend_core.db.models import ContextItem, Ticket
from backend_core.repositories.context_item import ContextItemRepository
from backend_core.repositories.step_input import StepInputRepository
from backend_core.schemas.assessment_rules import AssessmentRules
from backend_core.schemas.booking import BookingDraft, BookingRequest, LegacyBookingRequest
from backend_core.schemas.booking_rules import BookingRules, PricingRules, ServiceRules
from backend_core.schemas.pricing_rules import PricingRules as PricingPlans
from backend_core.schemas.service_rules import ServiceRules as ServiceCatalogue
from backend_core.schemas.setup import WorkflowConfig
from backend_core.schemas.state import StepProgress
from backend_core.services.pricing_service import PricingService
from executors.step_executor import StepExecutor
from handlers.registration import HandlerRegistryFactory
from services.input_registration import InputResolverFactory
from services.step_execution import StepExecutionService

from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_booking_draft import draft_data
from .test_booking_request import booking_request
from .test_input_registration import _context, _link_property, readers
from .test_job_attempt_integration import _claim, _new_claim_case, _seed_unclaimed_job, _snapshot, _validation_result
from .test_job_resumption import _custom_case, _discover, _finish, _start
from .test_pricing_rules import pricing_data
from .test_service_rules import catalogue


SEED = Path(__file__).resolve().parents[4] / "infra/local/booking-rules.sql"
REGULAR = "regular_bathroom_cleaning"
DEEP = "deep_bathroom_cleaning"

pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1",
    reason="Tests use the real booking keys and require isolated PostgreSQL",
)


def _seed(session):
    session.execute(text(SEED.read_text(encoding="utf-8")))
    return {item.key: item for item in session.scalars(select(ContextItem).where(
        ContextItem.key.in_(["service_rules", "pricing_rules"]), ContextItem.version == 1,
    ))}


def test_service_coverage_and_owner_review(db_session, booking_request):
    with db_session.begin():
        data = _seed(db_session)["service_rules"].content_json
    rules = ServiceRules.model_validate(data)
    request = LegacyBookingRequest.model_validate(booking_request)
    location = dict(country_code="AU", postcode="2000")
    assert rules.service_area.postcodes == []
    assert rules.assess_request(request, **location) == "owner_review_required"
    assert rules.review_only_services == ["shower_only"]

    # Synthetic coverage only. Never publish a postcode from the test.
    rules.service_area.postcodes = ["2000"]
    assert rules.assess_request(request, **location) == "valid"
    deep = LegacyBookingRequest.model_validate(booking_request | {"service": DEEP, "bathroom_count": 3})
    assert rules.assess_request(deep, **location) == "valid"
    assert rules.assess_request(request, country_code="NZ", postcode="2000") == "unsupported_service"
    for change in (
        {"service": "shower_only"}, {"bathroom_count": 4},
        {"condition_flags": ["heavy_buildup", "fragile_surfaces"]},
    ):
        changed = LegacyBookingRequest.model_validate(booking_request | change)
        assert rules.assess_request(changed, **location) == "owner_review_required"
    with pytest.raises(ValidationError):
        ServiceRules.model_validate(data | {"review_only_services": [REGULAR]})


def _prepare_quote():
    file = SEED.parent / "workflows/prepare_quote.json"
    return WorkflowConfig.model_validate_json(file.read_bytes()).definition


def _booking_case(session, request, postcode="2000", *, approval=False):
    # Reproduce the original stored Workflow for legacy requests and price lists.
    workflow = _prepare_quote()
    for step, key in ((workflow.steps[0], "service_rules"), (workflow.steps[2], "pricing_rules")):
        step.inputs = [item for item in step.inputs if item.source != "context" or item.key == key]
    if not approval:
        # Quote generation tests end at the draft.
        workflow.steps.pop()
    case = replace(_new_claim_case(), workflow=workflow)
    case.initial_state.jobs[0].steps = [StepProgress(key=step.key, status="idle") for step in workflow.steps]

    drafts = _seed(session)
    drafts["pricing_rules"].is_active = True
    draft = drafts["service_rules"]
    content = draft.content_json | {"service_area": {"country_code": "AU", "postcodes": ["2000"]}}
    active = ContextItem(key=draft.key, kind=draft.kind, version=2, content_json=content, is_active=True)
    session.add(active)
    _seed_unclaimed_job(session, case)
    _link_property(session, case, postcode=postcode)
    session.get(Ticket, case.ticket_id).request_json = request
    claim = _claim(session, case)
    active.is_active = False
    drafts["pricing_rules"].is_active = False
    return case, claim


def _validate_request(readers, case, claim):
    executor = StepExecutor(HandlerRegistryFactory(readers).build(), InputResolverFactory(readers).build())
    execution = StepExecutionService(readers, claim, executor, assert_healthy=lambda: None)
    return execution.execute(case.workflow.steps[0], claim.state_version)


@pytest.mark.parametrize("postcode, change, outcome", [
    ("2000", {}, "valid"),
    ("2001", {}, "unsupported_service"),
    ("2000", {"condition_flags": ["unsure"]}, "owner_review_required"),
    ("2000", {"bathroom_count": 0}, None),
])
def test_validation_step_uses_ticket_property_and_pinned_rules(db_session, readers, booking_request,
                                                             postcode, change, outcome):
    with db_session.begin():
        case, claim = _booking_case(db_session, booking_request | change, postcode)

    result = _validate_request(readers, case, claim)
    saved = _snapshot(db_session, case)
    run, = saved["step_runs"]
    job = result.state_data.jobs[0]
    assert run["outcome"] == job.steps[0].outcome == outcome
    assert run["status"] == ("completed" if outcome else "failed")
    assert not saved["job_outputs"]
    if outcome == "unsupported_service":
        assert job.outcome == "declined"
    if outcome == "valid":
        assert job.steps[1].status == "skipped"
    if outcome == "owner_review_required":
        assert job.steps[1].key == "owner_review" and job.steps[1].status == "idle"
        assert job.steps[2].status == "idle"


def test_new_catalogue_preserves_pinned_service_rules(db_session, readers, booking_request, catalogue):
    with db_session.begin():
        case, claim = _booking_case(db_session, booking_request)
        # ContextItem revision 2 still has the original unversioned format.
        db_session.add(ContextItem(
            key="service_rules", kind="rule", version=3, is_active=True, content_json=catalogue,
        ))
    with db_session.begin():
        active = db_session.scalars(select(ContextItem.content_json).where(
            ContextItem.key == "service_rules", ContextItem.is_active,
        )).one()
        assert ServiceCatalogue.model_validate(active).model_dump(mode="json") == catalogue
        with pytest.raises(ValidationError):
            ServiceRules.model_validate(active)

    result = _validate_request(readers, case, claim)
    assert result.state_data.jobs[0].steps[0].outcome == "valid"


def test_six_exact_trial_rates_in_cents_without_inventing_durations(db_session):
    with db_session.begin():
        data = _seed(db_session)["pricing_rules"].content_json
    pricing = PricingRules.model_validate(data)
    assert pricing.currency == "AUD" and len(pricing.rates) == 6
    for service, amounts in ((REGULAR, [8900, 14900, 20900]), (DEEP, [13900, 24900, 34900])):
        for count, amount in enumerate(amounts, 1):
            rate = pricing.rate_for(service, count)
            assert rate.total_minor == amount
            assert rate.estimated_duration_minutes == (120 if (service, count) == (REGULAR, 2) else None)
    for service, count in (("shower_only", 1), (REGULAR, 4), (DEEP, True)):
        with pytest.raises(LookupError):
            pricing.rate_for(service, count)
    with pytest.raises(ValidationError, match="Duplicate"):
        PricingRules.model_validate(data | {"rates": data["rates"] * 2})
    for change in ({"total_minor": 89.50}, {"total_minor": -1}, {"estimated_duration_minutes": 0}):
        with pytest.raises(ValidationError):
            PricingRules.model_validate(data | {"rates": [data["rates"][0] | change]})


def test_inactive_drafts_then_pinned_booking_inputs_survive_publication(db_session, readers):
    with db_session.begin():
        drafts = _seed(db_session)
        assert set(drafts) == {"service_rules", "pricing_rules"}
        assert all(item.kind == "rule" and not item.is_active for item in drafts.values())
        ids = {item.id for item in drafts.values()}
        case = _custom_case(
            db_session, {"inputs": [{"source": "context", "key": "service_rules"}]},
            {"inputs": [{"source": "context", "key": "pricing_rules"}]},
        )
    assert _discover(db_session, case) is None
    with db_session.begin():
        drafts["service_rules"].is_active = True
    assert _discover(db_session, case) is None
    with db_session.begin():
        drafts["pricing_rules"].is_active = True
    assert _discover(db_session, case) is not None
    with db_session.begin():
        claim = _claim(db_session, case)
        selected = StepInputRepository(db_session).context_items(claim.state_data.jobs[0].job_context_id)
        assert {item.id for item in selected} == ids
        started = _start(db_session, case, claim.state_version)
    resolve = InputResolverFactory(readers).build()["context"]
    assert resolve("service_rules", _context(case, started))["frequency"] == "one_off"
    with db_session.begin():
        validated = _finish(db_session, case, started, _validation_result())
        drafts["pricing_rules"].is_active = False
        new_rate = {"service": REGULAR, "bathroom_count": 2, "total_minor": 15900}
        db_session.add(ContextItem(
            key="pricing_rules", version=2, kind="rule", is_active=True,
            content_json={"currency": "AUD", "rates": [new_rate]},
        ))
    with db_session.begin():
        repeated = _seed(db_session)
        assert {item.id for item in repeated.values()} == ids
        assert repeated["service_rules"].is_active and not repeated["pricing_rules"].is_active
        assert db_session.scalar(select(ContextItem.is_active).where(
            ContextItem.key == "pricing_rules", ContextItem.version == 2,
        ))
        quote_step = _start(db_session, case, validated.state_version, 1)
    # A fresh resolver reads the saved links even when the active price has changed.
    resolve = InputResolverFactory(readers).build()["context"]
    pricing = PricingRules.model_validate(resolve("pricing_rules", _context(case, quote_step)))
    assert pricing.rate_for(REGULAR, 2).total_minor == 14900


def test_seed_rejects_a_conflicting_version_without_partial_writes(db_session):
    with db_session.begin():
        db_session.add(ContextItem(key="pricing_rules", version=1, kind="rule", content_json={"other": True}))
    with pytest.raises(DBAPIError, match="already exists with different content"), db_session.begin():
        _seed(db_session)
    with db_session.begin():
        assert db_session.scalar(select(ContextItem).where(ContextItem.key == "service_rules")) is None
        assert db_session.scalar(select(ContextItem.content_json).where(
            ContextItem.key == "pricing_rules",
        )) == {"other": True}


def _resolve_after_publication(db_session, readers, key, initial, revised):
    with db_session.begin():
        original = ContextItem(key=key, kind="rule", version=1, is_active=True, content_json=initial)
        db_session.add(original)
        case = _custom_case(db_session, {"inputs": [{"source": "context", "key": key}]})
        claim = _claim(db_session, case)
        context = _context(case, _start(db_session, case, claim.state_version))
    with db_session.begin():
        original.is_active = False
        db_session.flush()
        db_session.add(ContextItem(key=key, kind="rule", version=2, is_active=True, content_json=revised))
    return InputResolverFactory(readers).build()["context"](key, context)


def test_assessment_uses_the_pinned_questions_after_publication(db_session, readers, assessment_data):
    factors = assessment_data["factors"].copy()
    factors[2] = factors[2] | {"review_on": ["unsure"]}
    value = _resolve_after_publication(
        db_session, readers, "assessment_rules", assessment_data, assessment_data | {"factors": factors},
    )
    rules = AssessmentRules.model_validate(value)
    assert rules.model_dump(mode="json") == assessment_data
    result = rules.assess_scope("short_assessment", booking={}, bathroom={"screen": True, "buildup": "heavy"})
    assert result.review_factors == ["buildup"]


def test_pricing_uses_the_pinned_plan_after_a_rate_change(db_session, readers, pricing_data):
    plans = pricing_data["plans"].copy()
    plans[0] = plans[0] | {"bathroom_pricing": {"hourly_rate_minor": 8800}}
    value = _resolve_after_publication(
        db_session, readers, "pricing_rules", pricing_data, pricing_data | {"plans": plans},
    )
    rules = PricingPlans.model_validate(value)
    assert rules.model_dump(mode="json") == pricing_data
    assert rules.get_plan("bathroom_pricing").bathroom_pricing.hourly_rate_minor == 7200
    assert rules.get_plan("flat").rate_for(2).total_minor == 15000


def test_combined_rules_use_the_three_pinned_revisions(db_session, booking_configuration, draft_data):
    repository = ContextItemRepository(db_session)
    draft_data["assessment"]["bathrooms"][0]["answers"]["buildup"] = "heavy"
    with db_session.begin():
        selected = repository.publish_booking_rules({
            key: repository.create_draft(key=key, version=revision, content_json=content)
            for revision, (key, content) in enumerate(booking_configuration.items(), start=4)
        })
        inputs = [{"source": "context", "key": key} for key in selected.item_ids]
        case = _custom_case(db_session, {"inputs": inputs})
        request = BookingRequest.from_draft(BookingDraft.model_validate(draft_data), selected)
        db_session.get(Ticket, case.ticket_id).request_json = request.model_dump(mode="json")
        claim = _claim(db_session, case)
        context_id = claim.state_data.jobs[0].job_context_id
    with db_session.begin():
        plans = booking_configuration["pricing_rules"]["plans"].copy()
        plans[0] = plans[0] | {"bathroom_pricing": {"hourly_rate_minor": 8800}}
        revised_id = repository.create_draft(
            key="pricing_rules", version=7, content_json=booking_configuration["pricing_rules"] | {"plans": plans},
        )
        current = repository.publish_booking_rules({"pricing_rules": revised_id})
        assert current.item_ids == selected.item_ids | {"pricing_rules": revised_id}

    with db_session.begin():
        pinned = StepInputRepository(db_session).context_items(context_id)
        assert {item.key: item.id for item in pinned} == selected.item_ids
        rules = BookingRules.model_validate({item.key: item.content_json for item in pinned})
        assert rules.model_dump(mode="json") == booking_configuration
        saved = BookingRequest.model_validate(db_session.get(Ticket, case.ticket_id).request_json)
        assert saved == request
        confirmed = repository.get_booking_rules(saved.configuration.model_dump())
        assert confirmed == selected
        result = saved.validate_against(confirmed)
        assert result.complete and result.requires_review
        reason, = result.review_reasons
        assert (reason.bathroom_index, reason.factor, reason.value) == (0, "buildup", "heavy")
        price = PricingService(confirmed).calculate(saved)
        assert (price.total_minor, price.estimated_duration_minutes) == (12800, 125)
        with pytest.raises(ValueError, match="revisions"):
            PricingService(current).calculate(saved)
        assert repository.get_booking_rules() == current


@pytest.mark.parametrize("key, schema", [
    ("service_rules", ServiceRules), ("assessment_rules", AssessmentRules), ("pricing_rules", PricingRules),
    ("pricing_rules", PricingPlans),
])
def test_resolver_leaves_booking_rule_validation_to_the_caller(db_session, readers, key, schema):
    content = {"unexpected": True}
    with db_session.begin():
        db_session.add(ContextItem(key=key, version=1, kind="rule", content_json=content, is_active=True))
        case = _custom_case(db_session, {"inputs": [{"source": "context", "key": key}]})
        claim = _claim(db_session, case)
        context = _context(case, _start(db_session, case, claim.state_version))
    value = InputResolverFactory(readers).build()["context"](key, context)
    assert value == content
    with pytest.raises(ValidationError):
        schema.model_validate(value)
