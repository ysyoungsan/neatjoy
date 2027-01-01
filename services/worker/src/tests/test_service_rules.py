"""Configurable service catalogue, independent of any published service offering."""

import json

import pytest
from pydantic import ValidationError

from backend_core.schemas.service_rules import ServiceRules


@pytest.fixture
def catalogue():
    return {
        "schema_version": 2,
        "services": [{
            "key": "bathroom_cleaning",
            "name": "Bathroom Cleaning",
            "description": "Residential bathroom cleaning",
            "inclusions": ["Mirrors"],
            "exclusions": ["Restoration"],
            "frequencies": ["one_off"],
            "assessment_profile": "bathroom_assessment",
            "pricing_plan": "bathroom_pricing",
            "eligibility": {"owner_review_required": False, "max_bathrooms_for_auto_quote": 2},
        }],
        "frequencies": [{"key": "one_off", "name": "One-off", "type": "once"}],
        "service_area": {"country_code": "AU", "postcodes": ["2000"]},
    }


@pytest.fixture
def request_details():
    return dict(service="bathroom_cleaning", frequency="one_off", bathroom_count=2,
                country_code="AU", postcode="2000")


def test_one_service_round_trips_without_inventing_values(catalogue, request_details):
    rules = ServiceRules.model_validate_json(json.dumps(catalogue))
    assert rules == ServiceRules.model_validate(catalogue)
    assert rules.model_dump(mode="json") == catalogue
    service = rules.get_service("bathroom_cleaning")
    assert service.assessment_profile == "bathroom_assessment"
    assert service.pricing_plan == "bathroom_pricing"
    assert rules.get_service("unknown") is None
    assert rules.assess_eligibility(**request_details) == "valid"


def test_each_service_controls_its_own_frequencies_and_eligibility(catalogue, request_details):
    catalogue["frequencies"].append({
        "key": "every_three_weeks", "name": "Every three weeks", "type": "recurring", "interval_weeks": 3,
    })
    catalogue["services"].append(catalogue["services"][0] | {
        "key": "custom_clean", "name": "Custom clean", "frequencies": ["every_three_weeks"],
        "eligibility": {"owner_review_required": True},
    })
    rules = ServiceRules.model_validate(catalogue)
    assert rules.model_dump(mode="json") == catalogue
    recurring = request_details | {"frequency": "every_three_weeks"}
    assert rules.assess_eligibility(**recurring) == "unsupported_service"
    assert rules.assess_eligibility(**(recurring | {"service": "custom_clean"})) == "owner_review_required"
    assert rules.assess_eligibility(**request_details) == "valid"


@pytest.mark.parametrize("change, expected", [
    ({"service": "unknown"}, "unsupported_service"),
    ({"frequency": "unknown"}, "unsupported_service"),
    ({"country_code": "NZ"}, "unsupported_service"),
    ({"postcode": "2001", "bathroom_count": 3}, "unsupported_service"),
    ({"bathroom_count": 3}, "owner_review_required"),
])
def test_service_eligibility(catalogue, request_details, change, expected):
    rules = ServiceRules.model_validate(catalogue)
    assert rules.assess_eligibility(**(request_details | change)) == expected


def test_unconfirmed_coverage_still_requires_owner_review(catalogue, request_details):
    catalogue["service_area"]["postcodes"] = []
    rules = ServiceRules.model_validate(catalogue)
    assert rules.assess_eligibility(**request_details) == "owner_review_required"
    assert rules.assess_eligibility(**(request_details | {"country_code": "NZ"})) == "unsupported_service"


@pytest.mark.parametrize("count", [0, -1, True, 1.5, "1"])
def test_invalid_counts_cannot_qualify_for_automatic_quoting(catalogue, request_details, count):
    with pytest.raises(ValueError):
        ServiceRules.model_validate(catalogue).assess_eligibility(**(request_details | {"bathroom_count": count}))


@pytest.mark.parametrize("change", [
    {"schema_version": 1}, {"schema_version": 2.0}, {"schema_version": 3},
    {"services": []}, {"frequencies": []}, {"frequency": "one_off"},
    {"service_area": {"country_code": "AU", "postcodes": ["2000", "2000"]}},
    {"service_area": {"country_code": "AU", "postcodes": ["200"]}},
])
def test_invalid_catalogue(catalogue, change):
    with pytest.raises(ValidationError):
        ServiceRules.model_validate(catalogue | change)


@pytest.mark.parametrize("key", ["services", "frequencies"])
def test_keys_are_unique_even_when_labels_differ(catalogue, key):
    catalogue[key].append(catalogue[key][0] | {"name": "Another name"})
    with pytest.raises(ValidationError):
        ServiceRules.model_validate(catalogue)


@pytest.mark.parametrize("change", [
    {"key": "invalid key"}, {"name": " "}, {"description": ""}, {"inclusions": ["\t"]},
    {"exclusions": [" mirrors "]}, {"assessment_profile": "invalid key"}, {"pricing_plan": ""},
    {"frequencies": []}, {"frequencies": ["one_off", "one_off"]}, {"frequencies": ["unknown"]},
    {"eligibility": {"owner_review_required": False}},
    {"eligibility": {"owner_review_required": False, "max_bathrooms_for_auto_quote": 0}},
    {"eligibility": {"owner_review_required": 1}}, {"is_active": True},
])
def test_invalid_service_definition(catalogue, change):
    catalogue["services"][0].update(change)
    with pytest.raises(ValidationError):
        ServiceRules.model_validate(catalogue)


@pytest.mark.parametrize("change", [
    {"type": "unsupported"}, {"interval_weeks": 1}, {"interval_weeks": None},
    {"type": "recurring"}, {"type": "recurring", "interval_weeks": 0},
    {"type": "recurring", "interval_weeks": True}, {"type": "recurring", "interval_weeks": 1.5},
])
def test_only_recurring_frequencies_have_a_positive_whole_week_interval(catalogue, change):
    catalogue["frequencies"][0].update(change)
    with pytest.raises(ValidationError):
        ServiceRules.model_validate(catalogue)
