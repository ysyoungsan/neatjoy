"""Booking request v1 and the side-effect-free validation handler."""

import json
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend_core.db.models import Property
from backend_core.schemas.booking import LegacyBookingRequest
from backend_core.schemas.workflow import StepResult
from handlers.booking import ValidateRequestHandler
from handlers.registration import HandlerRegistryFactory
from schemas import StepIdentity


@pytest.fixture
def booking_request():
    return {
        "schema_version": 1, "frequency": "one_off", "service": "regular_bathroom_cleaning",
        "bathroom_count": 2, "condition_flags": [],
    }


@pytest.mark.parametrize("fields", [
    {},
    {"preferred_date": "2028-02-29", "preferred_time": "morning", "access_notes": "x" * 500},
    {"service": "deep_bathroom_cleaning", "bathroom_count": 4, "preferred_time": "afternoon"},
    {"service": "shower_only", "condition_flags": ["heavy_buildup", "fragile_surfaces"]},
])
def test_request_round_trips_json_without_adding_omitted_fields(booking_request, fields):
    data = booking_request | fields
    assert LegacyBookingRequest.model_validate(data).model_dump(mode="json") == data
    assert LegacyBookingRequest.model_validate_json(json.dumps(data)).model_dump(mode="json") == data


def test_all_required_fields_must_be_supplied(booking_request):
    for key in booking_request:
        with pytest.raises(ValidationError):
            LegacyBookingRequest.model_validate({k: v for k, v in booking_request.items() if k != key})


@pytest.mark.parametrize("change", [
    {"schema_version": True}, {"schema_version": 1.0}, {"schema_version": 2},
    {"frequency": "weekly"}, {"service": "house_cleaning"},
    {"bathroom_count": True}, {"bathroom_count": 0}, {"bathroom_count": "2"}, {"bathroom_count": 2.0},
    {"condition_flags": None}, {"condition_flags": "heavy_buildup"}, {"condition_flags": ["unknown"]},
    {"condition_flags": ["unsure", "unsure"]}, {"preferred_date": None}, {"preferred_date": "2027-02-29"},
    {"preferred_date": "20270101"}, {"preferred_date": "2027-01-01T00:00:00"}, {"preferred_date": 1},
    {"preferred_time": None}, {"preferred_time": "evening"}, {"access_notes": None},
    {"access_notes": " \t\n"}, {"access_notes": "x" * 501}, {"total_minor": 100},
    {"property_id": "injected"}, {"postcode": "2000"}, {"service_rules": {}},
])
def test_request_rejects_invalid_or_untrusted_fields(booking_request, change):
    with pytest.raises(ValidationError):
        LegacyBookingRequest.model_validate(booking_request | change)


@pytest.fixture
def inputs(booking_request):
    return {
        "booking_request": booking_request,
        "property": Property(country_code="AU", postcode="2000"),
        "service_rules": {
            "frequency": "one_off", "service_area": {"country_code": "AU", "postcodes": ["2000"]},
            "automatic_quote_services": [booking_request["service"]],
            "review_only_services": ["shower_only"],
            "max_bathrooms_for_auto_quote": 2, "review_if_condition_flags_present": True,
        },
    }


@pytest.fixture
def identity():
    return StepIdentity(uuid4(), uuid4(), uuid4(), uuid4(), "validate_request", "test:validate")


def test_registration_is_retry_safe_and_follows_the_supplied_policy(inputs, identity):
    sessions = Mock()
    registry = HandlerRegistryFactory(sessions).build()
    validate_request = registry.resolve("validate_request")
    assert isinstance(validate_request, ValidateRequestHandler)
    assert registry.supports_retry("validate_request")
    assert not registry.supports_reconciliation("validate_request")
    expected = StepResult(status="completed", outcome="valid")
    assert validate_request(inputs, identity) == validate_request(inputs, identity) == expected
    inputs["service_rules"]["max_bathrooms_for_auto_quote"] = 1
    assert validate_request(inputs, identity).outcome == "owner_review_required"
    inputs["booking_request"]["service"] = "deep_bathroom_cleaning"
    assert validate_request(inputs, identity).outcome == "unsupported_service"
    sessions.assert_not_called()


@pytest.mark.parametrize("change", [
    {"booking_request": {"access_notes": "sensitive"}}, {"service_rules": {}},
    {"property": None}, {"property": {"country_code": "AU", "postcode": "2000"}},
])
def test_malformed_inputs_fail_without_declining_or_exposing_data(inputs, identity, change):
    assert ValidateRequestHandler()(inputs | change, identity) == StepResult(status="failed")
