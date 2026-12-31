"""Exercise the editable trial files with the real booking Workflow on disposable PostgreSQL."""

import json
import os
from pathlib import Path

import pytest
from sqlalchemy import select

from backend_core.db.models import Approval, Quote
from backend_core.repositories.context_item import ContextItemRepository
from backend_core.schemas.booking import BookingDraft, BookingRequest
from backend_core.schemas.booking_rules import BookingRules
from backend_core.services.pricing_service import PricingService

from .test_booking_workflow import _confirm, _publish, _run
from .test_input_registration import readers


RULES = Path(__file__).resolve().parents[4] / "infra/local/booking-rules"
pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1", reason="Requires disposable PostgreSQL",
)


@pytest.fixture
def trial_rules():
    data = {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in RULES.glob("*.json")}
    BookingRules.model_validate(data)
    return data


@pytest.fixture
def trial_draft():
    return {
        "service": "bathroom_cleaning", "frequency": "one_off",
        "assessment": {
            "booking": {"concerns": []},
            "bathrooms": [
                {"answers": {"size": "standard", "buildup": "light", "shower": True, "glass_screen": True}},
                {"answers": {"size": "compact", "buildup": "moderate", "shower": False}},
            ],
        },
    }


def test_trial_questions_and_prices_use_the_published_files(db_session, trial_rules, trial_draft):
    with db_session.begin():
        published = _publish(db_session, trial_rules)
    with db_session.begin():
        config = ContextItemRepository(db_session).get_booking_rules()
    assert config.item_ids == published.item_ids
    assert config.rules.model_dump(mode="json") == trial_rules

    rooms = trial_draft["assessment"]["bathrooms"]
    del rooms[0]["answers"]["glass_screen"]
    incomplete = BookingDraft.model_validate(trial_draft)
    check = incomplete.assess(config.rules)
    assert [(q.bathroom_index, q.factor) for q in check.missing_required] == [(0, "glass_screen")]
    with pytest.raises(ValueError, match="Incomplete"):
        BookingRequest.from_draft(incomplete, config)

    rooms[0]["answers"]["glass_screen"] = True
    pricing = PricingService(config)
    request = BookingRequest.from_draft(BookingDraft.model_validate(trial_draft), config)
    price = pricing.calculate(request)
    assert [room.estimated_minutes for room in price.bathrooms] == [60, 65]
    assert [item.amount_minor for item in price.adjustments] == [-1000]
    assert (price.estimated_duration_minutes, price.total_minor) == (135, 15700)

    rooms.pop()
    single = pricing.calculate(BookingRequest.from_draft(BookingDraft.model_validate(trial_draft), config))
    assert single.minimum_adjustment_minor == 900 and single.total_minor == 8900


@pytest.mark.parametrize("postcode, outcome", [("2154", "valid"), ("9999", "unsupported_service")])
def test_trial_workflow_checks_coverage_before_offering_a_quote(
    db_session, readers, trial_rules, trial_draft, postcode, outcome,
):
    with db_session.begin():
        case = _confirm(db_session, trial_rules, trial_draft, postcode=postcode)
    result = _run(db_session, readers, case)
    assert result.job.steps[0].outcome == outcome
    with db_session.begin():
        quote = db_session.scalar(select(Quote).where(Quote.ticket_id == case.ticket_id))
        if outcome == "unsupported_service":
            assert result.job.outcome == "declined" and quote is None
            return
        assert (quote.status, quote.currency, quote.total_minor) == ("offered", "AUD", 15700)
        assert quote.scope_json["estimated_duration_minutes"] == 135
        service = trial_rules["service_rules"]["services"][0]
        assert quote.scope_json["inclusions"] == service["inclusions"]
        assert quote.scope_json["exclusions"] == service["exclusions"]


@pytest.mark.parametrize("reason", ["heavy", "extra_large", "fragile_surfaces", "hazards", "outside_scope", "count"])
def test_trial_exceptions_wait_for_owner_before_pricing(db_session, readers, trial_rules, trial_draft, reason):
    assessment = trial_draft["assessment"]
    rooms = assessment["bathrooms"]
    if reason == "count":
        rooms.extend(rooms.copy())
    elif reason == "heavy":
        rooms[1]["answers"]["buildup"] = reason
    elif reason == "extra_large":
        rooms[1]["answers"]["size"] = reason
    else:
        assessment["booking"]["concerns"] = [reason]
    with db_session.begin():
        case = _confirm(db_session, trial_rules, trial_draft, postcode="2155")
    result = _run(db_session, readers, case)
    assert result.job.steps[0].outcome == "owner_review_required" and result.status == "waiting"
    with db_session.begin():
        assert db_session.scalar(select(Quote.id).where(Quote.ticket_id == case.ticket_id)) is None
        review = db_session.scalars(select(Approval).where(Approval.ticket_id == case.ticket_id)).one()
        assert (review.decision_maker, review.decision) == ("owner", "pending")
