"""Cross-configuration checks for the three booking ContextItems."""

import json

import pytest
from pydantic import ValidationError

from backend_core.schemas.booking_rules import BookingRules

from .test_assessment_rules import assessment_data
from .test_pricing_rules import pricing_data
from .test_service_rules import catalogue


@pytest.fixture
def booking_configuration(catalogue, assessment_data, pricing_data):
    pricing_data["plans"][0]["workload"]["minute_adjustments"] = {
        "screen": {"true": 5, "false": 0},
        "buildup": {"light": 0, "heavy": 20},
    }
    return {"service_rules": catalogue, "assessment_rules": assessment_data, "pricing_rules": pricing_data}


def test_configuration_round_trip_and_shared_plan(booking_configuration, catalogue):
    services = catalogue["services"]
    services.append(services[0] | {"key": "another_clean", "assessment_profile": "short_assessment"})
    rules = BookingRules.model_validate_json(json.dumps(booking_configuration))
    assert rules == BookingRules.model_validate(booking_configuration)
    assert rules.model_dump(mode="json") == booking_configuration
    for service in rules.service_rules.services:
        plan = rules.pricing_rules.get_plan(service.pricing_plan)
        assert plan.workload.minutes_for({"screen": True, "buildup": "heavy"}) == 70


@pytest.mark.parametrize("key", ["service_rules", "assessment_rules", "pricing_rules"])
def test_three_independently_versioned_contracts_are_required(booking_configuration, key):
    with pytest.raises(ValidationError):
        BookingRules.model_validate({k: v for k, v in booking_configuration.items() if k != key})
    booking_configuration[key]["schema_version"] += 1
    with pytest.raises(ValidationError):
        BookingRules.model_validate(booking_configuration)


@pytest.mark.parametrize("change", [
    {"frequencies": ["unknown"]}, {"assessment_profile": "unknown"}, {"pricing_plan": "unknown"},
])
def test_service_links_must_resolve(booking_configuration, catalogue, change):
    catalogue["services"][0].update(change)
    with pytest.raises(ValidationError, match="unknown|Unknown"):
        BookingRules.model_validate(booking_configuration)


def test_only_offered_frequencies_need_workflow_support(booking_configuration, catalogue, pricing_data):
    catalogue["frequencies"][0]["key"] = "single_visit"
    catalogue["frequencies"].append({"key": "regular", "name": "Regular", "type": "recurring", "interval_weeks": 3})
    service = catalogue["services"][0]
    service["frequencies"] = ["single_visit"]
    adjustment = pricing_data["plans"][0]["booking"]["adjustments"][0]
    adjustment["when"] = {"factor": "frequency", "operator": "in", "value": ["single_visit"]}
    assert BookingRules.model_validate(booking_configuration).model_dump(mode="json") == booking_configuration
    service["frequencies"].append("regular")
    with pytest.raises(ValidationError, match="Workflow"):
        BookingRules.model_validate(booking_configuration)


def test_shared_plan_must_fit_every_linked_profile(booking_configuration, catalogue, pricing_data):
    services = catalogue["services"]
    adjustment = {"key": "access_cost", "amount_minor": 200,
                  "when": {"factor": "access", "operator": "equals", "value": True}}
    pricing_data["plans"][0]["booking"]["adjustments"].append(adjustment)
    BookingRules.model_validate(booking_configuration)
    services.append(services[0] | {"key": "another_clean", "assessment_profile": "short_assessment"})
    with pytest.raises(ValidationError, match="access"):
        BookingRules.model_validate(booking_configuration)


@pytest.mark.parametrize("key", ["frequency", "bathroom_count"])
def test_questions_cannot_replace_booking_inputs(booking_configuration, assessment_data, key):
    assessment_data["factors"][0]["key"] = key
    assessment_data["profiles"][0]["factors"][0] = key
    with pytest.raises(ValidationError, match=key):
        BookingRules.model_validate(booking_configuration)


@pytest.mark.parametrize("key, table", [
    ("unknown", {"x": 0}), ("access", {"true": 5, "false": 0}), ("details", {"text": 5}),
    ("screen", {"true": 0}), ("screen", {"true": 5, "false": 0, "1": 5}),
    ("buildup", {"heavy": 20}), ("buildup", {"light": 0, "medium": 10, "heavy": 20}),
])
def test_workload_needs_required_bathroom_factors_and_valid_options(booking_configuration, pricing_data, key, table):
    pricing_data["plans"][0]["workload"]["minute_adjustments"] = {key: table}
    with pytest.raises(ValidationError, match=key):
        BookingRules.model_validate(booking_configuration)


def test_review_only_answers_can_remain_unpriced_but_cannot_generate_a_price(booking_configuration):
    rules = BookingRules.model_validate(booking_configuration)
    assessment = rules.assessment_rules.assess_scope(
        "bathroom_assessment", booking={}, bathroom={"screen": True, "buildup": "unsure"},
    )
    assert assessment.review_factors == ["buildup"]
    plan = rules.pricing_rules.get_plan("bathroom_pricing")
    with pytest.raises(LookupError, match="buildup"):
        plan.workload.minutes_for(assessment.answers)


@pytest.mark.parametrize("kind, table, invalid", [
    ("integer", {"0": 0, "1": 5}, "1.5"),
    ("integer", {"1": 5}, "01"),
    ("decimal", {"1": 5, "2.5": 15}, "NaN"),
    ("decimal", {"1.25": 5}, "other"),
    ("multi_choice", {"x": 0, "y": 10}, "z"),
])
def test_workload_keys_must_match_the_factor_type(booking_configuration, assessment_data, pricing_data,
                                                  kind, table, invalid):
    factor = assessment_data["factors"][-1]
    factor.update(type=kind, required=True)
    if kind == "multi_choice":
        factor["options"] = ["x", "y"]
    pricing_data["plans"][0]["workload"]["minute_adjustments"] = {"details": table}
    BookingRules.model_validate(booking_configuration)
    table[invalid] = 5
    with pytest.raises(ValidationError):
        BookingRules.model_validate(booking_configuration)


@pytest.mark.parametrize("factor, operator, value", [
    ("frequency", "equals", "unknown"), ("frequency", "contains", "one_off"),
    ("frequency", "in", ["one_off", "unused"]), ("bathroom_count", "gt", True),
    ("bathroom_count", "equals", True), ("bathroom_count", "in", [1, 2.5]),
    ("bathroom_count", "equals", 0), ("bathroom_count", "contains", 1),
    ("access", "equals", 1), ("access", "contains", True),
    ("screen", "equals", True), ("unknown", "equals", True),
])
def test_booking_adjustments_check_scope_operator_and_value(booking_configuration, catalogue, pricing_data,
                                                            factor, operator, value):
    catalogue["frequencies"].append({"key": "unused", "name": "Unused", "type": "once"})
    adjustment = pricing_data["plans"][0]["booking"]["adjustments"][0]
    adjustment["when"] = {"factor": factor, "operator": operator, "value": value}
    with pytest.raises(ValidationError):
        BookingRules.model_validate(booking_configuration)


def test_fixed_rates_cover_automatic_counts_and_check_booking_conditions(booking_configuration, catalogue, pricing_data):
    service = catalogue["services"][0]
    service["pricing_plan"] = "flat"
    fixed = pricing_data["plans"][1]
    fixed["booking"] = {"setup_minutes": 0, "adjustments": [{"key": "supplies", "amount_minor": 500}]}
    BookingRules.model_validate(booking_configuration)
    fixed["rates"][0]["bathroom_count"] = 3
    with pytest.raises(ValidationError, match="automatic quote rate"):
        BookingRules.model_validate(booking_configuration)
    service["eligibility"] = {"owner_review_required": True}
    rules = BookingRules.model_validate(booking_configuration)
    with pytest.raises(LookupError):
        rules.pricing_rules.get_plan("flat").rate_for(1)
    fixed["booking"]["adjustments"][0]["when"] = {"factor": "screen", "operator": "equals", "value": False}
    with pytest.raises(ValidationError, match="screen"):
        BookingRules.model_validate(booking_configuration)
