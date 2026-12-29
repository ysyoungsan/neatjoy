"""Run the actual booking seed and Worker against disposable PostgreSQL."""

import os
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from backend_core.db.models import ContextItem
from backend_core.repositories.step_input import context_items
from backend_core.schemas.booking_rules import PricingRules, ServiceRules
from services.input_registration import build_input_resolvers

from .test_input_registration import _context, readers
from .test_job_attempt_integration import _claim, _validation_result
from .test_job_resumption import _custom_case, _discover, _finish, _start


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


def test_service_coverage_and_owner_review(db_session):
    with db_session.begin():
        data = _seed(db_session)["service_rules"].content_json
    rules = ServiceRules.model_validate(data)
    request = dict(frequency="one_off", service=REGULAR, bathroom_count=2,
                   condition_flags=[], country_code="AU", postcode="2000")
    assert rules.service_area.postcodes == []
    assert not rules.allows_automatic_quote(**request)
    assert rules.review_only_services == ["shower_only"]

    # Synthetic coverage only. Never publish a postcode from the test.
    rules.service_area.postcodes = ["2000"]
    assert rules.allows_automatic_quote(**request)
    assert rules.allows_automatic_quote(**(request | {"service": DEEP, "bathroom_count": 3}))
    for change in (
        {"service": "shower_only"}, {"service": "other"}, {"frequency": "weekly"},
        {"postcode": "2001"}, {"country_code": "NZ"}, {"bathroom_count": 4},
        {"bathroom_count": 0}, {"condition_flags": ["heavy_buildup", "fragile_surfaces"]},
    ):
        assert not rules.allows_automatic_quote(**(request | change))
    with pytest.raises(ValidationError):
        ServiceRules.model_validate(data | {"review_only_services": [REGULAR]})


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
        selected = context_items(db_session, claim.state_data.jobs[0].job_context_id)
        assert {item.id for item in selected} == ids
        started = _start(db_session, case, claim.state_version)
    resolve = build_input_resolvers(readers)["context"]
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
    resolve = build_input_resolvers(readers)["context"]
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


@pytest.mark.parametrize("key, schema", [("service_rules", ServiceRules), ("pricing_rules", PricingRules)])
def test_resolver_leaves_booking_rule_validation_to_the_caller(db_session, readers, key, schema):
    content = {"unexpected": True}
    with db_session.begin():
        db_session.add(ContextItem(key=key, version=1, kind="rule", content_json=content, is_active=True))
        case = _custom_case(db_session, {"inputs": [{"source": "context", "key": key}]})
        claim = _claim(db_session, case)
        context = _context(case, _start(db_session, case, claim.state_version))
    value = build_input_resolvers(readers)["context"](key, context)
    assert value == content
    with pytest.raises(ValidationError):
        schema.model_validate(value)
