"""Illustrative plans for the shared pricing contract. These are not published rates."""

import json

import pytest
from pydantic import ValidationError

from backend_core.schemas.booking_rules import PricingRules as LegacyPricingRules
from backend_core.schemas.pricing_rules import FixedRatePlan, PricingRules, WorkloadPlan


@pytest.fixture
def pricing_data():
    return {
        "schema_version": 2,
        "currency": "AUD",
        "plans": [
            {
                "key": "bathroom_pricing", "method": "workload",
                "workload": {
                    "base_minutes": 45,
                    "minute_adjustments": {
                        "size": {"small": 0, "medium": 5, "large": 15},
                        "condition": {"light": 0, "moderate": 15, "heavy": 35},
                    },
                },
                "bathroom_pricing": {"hourly_rate_minor": 7200},
                "booking": {
                    "setup_minutes": 10,
                    "adjustments": [{
                        "key": "multiple_bathrooms",
                        "when": {"factor": "bathroom_count", "operator": "gte", "value": 2},
                        "amount_minor": -1000,
                    }],
                },
                "constraints": {"minimum_total_minor": 10000, "rounding_minor": 100, "rounding_mode": "half_up"},
            },
            {
                "key": "flat", "method": "fixed_rate",
                "rates": [
                    {"bathroom_count": 1, "total_minor": 9000},
                    {"bathroom_count": 2, "total_minor": 15000, "estimated_duration_minutes": 115},
                ],
            },
        ],
    }


def test_plans_round_trip_without_inventing_prices_or_durations(pricing_data):
    rules = PricingRules.model_validate_json(json.dumps(pricing_data))
    assert rules == PricingRules.model_validate(pricing_data)
    assert rules.model_dump(mode="json") == pricing_data
    assert isinstance(rules.get_plan("bathroom_pricing"), WorkloadPlan)
    assert rules.get_plan("unknown") is None
    fixed = rules.get_plan("flat")
    assert isinstance(fixed, FixedRatePlan)
    assert fixed.rate_for(1).model_dump(mode="json") == {"bathroom_count": 1, "total_minor": 9000}
    assert fixed.rate_for(2).estimated_duration_minutes == 115
    with pytest.raises(ValidationError):
        LegacyPricingRules.model_validate(pricing_data)


@pytest.mark.parametrize("count", [0, 3, True, 1.0, "1"])
def test_fixed_rate_requires_an_exact_count(pricing_data, count):
    plan = PricingRules.model_validate(pricing_data).get_plan("flat")
    with pytest.raises(LookupError):
        plan.rate_for(count)


def test_bathrooms_use_independent_workloads_and_one_booking_adjustment(pricing_data):
    plan = PricingRules.model_validate(pricing_data).get_plan("bathroom_pricing")
    main = plan.workload.minutes_for({"size": "large", "condition": "moderate"})
    ensuite = plan.workload.minutes_for({"size": "small", "condition": "light"})
    assert (main, ensuite) == (75, 45)
    assert plan.booking.setup_minutes == 10
    assert plan.booking.applicable_adjustments({"bathroom_count": 1}) == []
    discount, = plan.booking.applicable_adjustments({"bathroom_count": 2})
    assert discount.amount_minor == -1000

    pricing_data["plans"][0]["bathroom_pricing"]["hourly_rate_minor"] = 8800
    revised = PricingRules.model_validate(pricing_data).get_plan("bathroom_pricing")
    assert revised.workload == plan.workload
    assert revised.bathroom_pricing != plan.bathroom_pricing


def test_configurable_features_and_explicit_zero_minutes(pricing_data):
    workload = pricing_data["plans"][0]["workload"]
    workload["minute_adjustments"] = {
        "features": {"glass": 5, "tub": 8}, "has_window": {"true": 4, "false": 0}, "level": {"0": -5, "1": 0},
    }
    plan = PricingRules.model_validate(pricing_data).get_plan("bathroom_pricing")
    assert plan.workload.minutes_for({"features": ["glass", "tub"], "has_window": True, "level": 1}) == 62
    assert plan.workload.minutes_for({"features": [], "has_window": False, "level": 0}) == 40
    with pytest.raises(ValueError, match="Duplicate"):
        plan.workload.minutes_for({"features": ["tub", "tub"], "has_window": True, "level": 0})


@pytest.mark.parametrize("answers", [
    {"size": "small"}, {"size": "small", "condition": "unsure"},
    {"size": "unknown", "condition": "light"}, {"size": False, "condition": "light"},
])
def test_absent_answers_and_unpriced_options_have_no_fallback(pricing_data, answers):
    plan = PricingRules.model_validate(pricing_data).get_plan("bathroom_pricing")
    with pytest.raises(LookupError):
        plan.workload.minutes_for(answers)


def test_skip_only_factors_explicitly_excluded_by_assessment(pricing_data):
    plan = pricing_data["plans"][0]
    plan["workload"]["minute_adjustments"] = {"screen_buildup": {"heavy": 20, "light": 0}}
    plan["booking"]["adjustments"][0]["when"] = {"factor": "parking", "operator": "equals", "value": "free"}
    rules = PricingRules.model_validate(pricing_data).get_plan("bathroom_pricing")
    with pytest.raises(LookupError, match="screen_buildup"):
        rules.workload.minutes_for({})
    with pytest.raises(LookupError, match="parking"):
        rules.booking.applicable_adjustments({})
    assert rules.workload.minutes_for({}, inapplicable={"screen_buildup"}) == 45
    assert rules.booking.applicable_adjustments({}, inapplicable={"parking"}) == []


@pytest.mark.parametrize("answer", [None, "", float("inf"), float("nan"), {}])
def test_invalid_workload_values_are_rejected(pricing_data, answer):
    plan = PricingRules.model_validate(pricing_data).get_plan("bathroom_pricing")
    with pytest.raises(ValueError):
        plan.workload.minutes_for({"size": answer, "condition": "light"})


def test_combined_adjustments_must_leave_a_positive_duration(pricing_data):
    pricing_data["plans"][0]["workload"]["minute_adjustments"] = {"a": {"x": -25}, "b": {"y": -20}}
    plan = PricingRules.model_validate(pricing_data).get_plan("bathroom_pricing")
    with pytest.raises(ValueError, match="positive"):
        plan.workload.minutes_for({"a": "x", "b": "y"})


def test_booking_operations_preserve_order_and_decimal_precision(pricing_data):
    booking = pricing_data["plans"][0]["booking"]
    booking["adjustments"].extend([
        {"key": "supplies", "amount_minor": 275},
        {"key": "repeat", "percentage": "-7.25",
         "when": {"factor": "frequency", "operator": "in", "value": ["weekly", "fortnightly"]}},
        {"key": "special_access", "multiplier": "1.05",
         "when": {"factor": "access", "operator": "equals", "value": True}},
    ])
    rules = PricingRules.model_validate_json(json.dumps(pricing_data))
    assert rules.model_dump(mode="json") == pricing_data
    plan = rules.get_plan("bathroom_pricing")
    selected = plan.booking.applicable_adjustments({"bathroom_count": 1, "frequency": "weekly", "access": True})
    assert [item.key for item in selected] == ["supplies", "repeat", "special_access"]
    with pytest.raises(LookupError, match="frequency"):
        plan.booking.applicable_adjustments({"bathroom_count": 1, "access": False})


@pytest.mark.parametrize("change", [
    {"schema_version": 1}, {"schema_version": True}, {"schema_version": 2.0}, {"schema_version": "2"},
    {"currency": "USD"}, {"plans": []}, {"extra": "value"},
])
def test_invalid_contract(pricing_data, change):
    with pytest.raises(ValidationError):
        PricingRules.model_validate(pricing_data | change)


@pytest.mark.parametrize("change", [
    {"key": "flat"}, {"method": "formula"}, {"method": "fixed_rate"}, {"rates": []},
    {"workload": None}, {"booking": None}, {"constraints": None},
    {"bathroom_pricing": {"hourly_rate_minor": 0}}, {"bathroom_pricing": {"hourly_rate_minor": 72.00}},
    {"bathroom_pricing": {"hourly_rate_minor": 2_147_483_648}},
])
def test_invalid_or_mixed_pricing_plans(pricing_data, change):
    pricing_data["plans"][0].update(change)
    with pytest.raises(ValidationError):
        PricingRules.model_validate(pricing_data)


@pytest.mark.parametrize("change", [
    {"bathroom_count": 2}, {"bathroom_count": False}, {"bathroom_count": 0},
    {"total_minor": 0}, {"total_minor": 1.5}, {"total_minor": 2_147_483_648},
    {"estimated_duration_minutes": None}, {"estimated_duration_minutes": 0},
])
def test_invalid_or_duplicate_exact_rates(pricing_data, change):
    pricing_data["plans"][1]["rates"][0].update(change)
    with pytest.raises(ValidationError):
        PricingRules.model_validate(pricing_data)


@pytest.mark.parametrize("change", [
    {"base_minutes": 0}, {"base_minutes": 1.5}, {"minute_adjustments": {"bad key": {"a": 1}}},
    {"minute_adjustments": {"size": {}}}, {"minute_adjustments": {"size": {"": 1}}},
    {"minute_adjustments": {"size": {"large": True}}}, {"minute_adjustments": {"size": {"small": None}}},
])
def test_invalid_workload(pricing_data, change):
    pricing_data["plans"][0]["workload"].update(change)
    with pytest.raises(ValidationError):
        PricingRules.model_validate(pricing_data)


@pytest.mark.parametrize("adjustment", [
    {}, {"amount_minor": 1.5}, {"amount_minor": True}, {"amount_minor": None},
    {"percentage": "-5", "amount_minor": -500}, {"multiplier": "0"}, {"multiplier": "-1"},
    {"percentage": "-100"}, {"percentage": 0.1}, {"percentage": "NaN"}, {"multiplier": "Infinity"},
    {"operation": "custom"}, {"amount_minor": 100, "when": None},
    {"amount_minor": 100, "when": {"factor": "level", "operator": "gt", "value": "large"}},
    {"key": "multiple_bathrooms", "amount_minor": -500},
])
def test_invalid_or_duplicate_adjustments(pricing_data, adjustment):
    pricing_data["plans"][0]["booking"]["adjustments"].append({"key": "extra"} | adjustment)
    with pytest.raises(ValidationError):
        PricingRules.model_validate(pricing_data)


@pytest.mark.parametrize("change", [
    {"minimum_total_minor": -1}, {"rounding_minor": 0}, {"rounding_minor": 0.5},
    {"rounding_mode": "custom"}, {"rounding_mode": None},
])
def test_invalid_pricing_constraints(pricing_data, change):
    pricing_data["plans"][0]["constraints"].update(change)
    with pytest.raises(ValidationError):
        PricingRules.model_validate(pricing_data)


def test_fractional_adjustments_on_fixed_rates_need_explicit_rounding(pricing_data):
    fixed = pricing_data["plans"][1]
    fixed["booking"] = {"setup_minutes": 0, "adjustments": [{"key": "special", "percentage": "1.5"}]}
    with pytest.raises(ValidationError, match="rounding"):
        PricingRules.model_validate(pricing_data)
    fixed["constraints"] = {"rounding_minor": 1, "rounding_mode": "up"}
    assert PricingRules.model_validate(pricing_data).model_dump(mode="json") == pricing_data
