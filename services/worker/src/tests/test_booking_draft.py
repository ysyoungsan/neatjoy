"""Shared draft and confirmed booking contracts, without the Worker runtime."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend_core.schemas.booking import BookingDraft, BookingRequest, LegacyBookingRequest
from backend_core.schemas.booking_rules import BookingConfiguration, BookingRules

from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_pricing_rules import pricing_data
from .test_service_rules import catalogue


@pytest.fixture
def configuration(booking_configuration):
    return BookingConfiguration(
        rules=BookingRules.model_validate(booking_configuration),
        item_ids={key: uuid4() for key in booking_configuration},
    )


@pytest.fixture
def draft_data():
    return {
        "service": "bathroom_cleaning", "frequency": "one_off", "bathroom_count": 2,
        "assessment": {
            "booking": {"access": False},
            "bathrooms": [
                {"label": "Main", "answers": {"screen": True, "buildup": "unsure"}},
                {"answers": {"screen": False}},
            ],
        },
        "preferred_date": "2028-02-29", "preferred_time": "morning", "access_notes": "Side gate",
    }


@pytest.mark.parametrize("data", [
    {}, {"bathroom_count": 3}, {"frequency": "one_off"}, {"service": "bathroom_cleaning"},
    {"service": "bathroom_cleaning", "assessment": {"booking": {"access": False}}},
    {"service": "bathroom_cleaning", "frequency": "one_off", "assessment": {"bathrooms": [{"answers": {}}]}},
])
def test_partial_information_is_valid_only_as_a_draft(configuration, data):
    draft = BookingDraft.model_validate_json(json.dumps(data))
    assert draft.validate_against(configuration.rules) == draft
    assert draft.model_dump(mode="json", exclude_unset=True) == data
    with pytest.raises(ValueError):
        BookingRequest.from_draft(draft, configuration)


def test_confirmation_uses_trusted_references_and_preserves_individual_answers(configuration, draft_data):
    draft = BookingDraft.model_validate(draft_data)
    request = BookingRequest.from_draft(draft, configuration)
    assert request.bathroom_count == 2
    assert request.configuration.model_dump() == configuration.item_ids
    expected = {key: value for key, value in draft_data.items() if key != "bathroom_count"}
    expected["schema_version"] = 2
    expected["configuration"] = {key: str(value) for key, value in configuration.item_ids.items()}
    assert request.model_dump(mode="json") == expected
    assert BookingRequest.model_validate_json(json.dumps(expected)) == request
    restored = BookingRequest.model_validate(expected)
    restored.validate_against(configuration)
    with pytest.raises(ValidationError):
        LegacyBookingRequest.model_validate(expected)
    assert draft.model_dump(mode="json") == draft_data


def test_service_and_frequency_keys_come_from_the_catalogue(booking_configuration, draft_data):
    catalogue = booking_configuration["service_rules"]
    catalogue["frequencies"][0]["key"] = "single_visit"
    catalogue["services"][0].update(key="custom_service", frequencies=["single_visit"])
    rules = BookingRules.model_validate(booking_configuration)
    config = BookingConfiguration(rules, {key: uuid4() for key in booking_configuration})
    draft_data.update(service="custom_service", frequency="single_visit")
    del draft_data["bathroom_count"]
    request = BookingRequest.from_draft(BookingDraft.model_validate(draft_data), config)
    assert request.bathroom_count == 2
    assert request.frequency == "single_visit"


def test_correction_drops_follow_ups_without_mutating_the_draft(configuration, draft_data):
    answers = draft_data["assessment"]["bathrooms"][0]["answers"]
    answers.update(screen=False, details="Old answer")
    draft = BookingDraft.model_validate(draft_data)
    checked = draft.validate_against(configuration.rules)
    assert checked.assessment.bathrooms[0].answers == {"screen": False}
    assert draft.assessment.bathrooms[0].answers == answers
    request = BookingRequest.from_draft(draft, configuration)
    assert request.assessment == checked.assessment
    request.assessment.bathrooms[0].answers["buildup"] = "heavy"
    with pytest.raises(ValueError, match="inapplicable"):
        request.validate_against(configuration)


@pytest.mark.parametrize("key", ["service", "frequency", "assessment"])
def test_confirmation_requires_a_complete_selection(configuration, draft_data, key):
    del draft_data[key]
    with pytest.raises(ValueError):
        BookingRequest.from_draft(BookingDraft.model_validate(draft_data), configuration)


@pytest.mark.parametrize("change", [
    {"service": "unlisted"}, {"frequency": "unlisted"}, {"bathroom_count": 3},
    {"assessment": {"bathrooms": []}}, {"assessment": {"booking": {"access": True}, "bathrooms": []}},
])
def test_unsupported_or_incomplete_booking_cannot_be_confirmed(configuration, draft_data, change):
    draft = BookingDraft.model_validate(draft_data | change)
    with pytest.raises(ValueError):
        BookingRequest.from_draft(draft, configuration)


@pytest.mark.parametrize("scope, answers", [
    ("booking", {}), ("booking", {"access": 0}), ("booking", {"screen": True}),
    ("bathroom", {}), ("bathroom", {"screen": True}), ("bathroom", {"screen": "false"}),
    ("bathroom", {"screen": True, "buildup": "unknown"}), ("bathroom", {"screen": True, "access": False}),
    ("bathroom", {"screen": False, "unknown": "value"}),
])
def test_every_applicable_answer_is_validated_per_scope(configuration, draft_data, scope, answers):
    if scope == "booking":
        draft_data["assessment"]["booking"] = answers
    else:
        draft_data["assessment"]["bathrooms"][1]["answers"] = answers
    draft = BookingDraft.model_validate(draft_data)
    with pytest.raises(ValueError):
        BookingRequest.from_draft(draft, configuration)


@pytest.mark.parametrize("change", [
    {"schema_version": 2}, {"configuration": {}}, {"customer_id": "injected"}, {"property_id": "injected"},
    {"customer_property_id": "injected"}, {"total_minor": 500}, {"condition_flags": []},
    {"service": None}, {"frequency": "bad key"}, {"preferred_date": "2027-02-29"},
    {"access_notes": " "}, {"preferred_time": None}, {"bathroom_count": True}, {"bathroom_count": 0},
    {"bathroom_count": 1}, {"assessment": None}, {"assessment": {"booking": {"access": None}}},
    {"assessment": {"bathrooms": [{"answers": {"x": float("nan")}}]}},
    {"assessment": {"bathrooms": [{"label": " ", "answers": {}}]}},
    {"assessment": {"bathrooms": [{"answers": {}, "price": 0}]}},
])
def test_invalid_or_backend_owned_fields_are_rejected(draft_data, change):
    with pytest.raises(ValidationError):
        BookingDraft.model_validate(draft_data | change)


@pytest.mark.parametrize("change", [
    {"schema_version": 1}, {"schema_version": 2.0}, {"bathroom_count": 2}, {"condition_flags": []},
    {"configuration": {}}, {"configuration": None}, {"assessment": {"bathrooms": []}},
    {"assessment": {"bathrooms": [{"label": "Main"}]}}, {"preferred_date": None}, {"quote_id": "injected"},
])
def test_confirmed_request_has_strict_wire_format(configuration, draft_data, change):
    request = BookingRequest.from_draft(BookingDraft.model_validate(draft_data), configuration)
    with pytest.raises(ValidationError):
        BookingRequest.model_validate(request.model_dump(mode="json") | change)


def test_every_revision_must_be_distinct_and_match_the_trusted_selection(configuration, draft_data):
    draft = BookingDraft.model_validate(draft_data)
    request = BookingRequest.from_draft(draft, configuration)
    for key in configuration.item_ids:
        revised = replace(configuration, item_ids=configuration.item_ids | {key: uuid4()})
        with pytest.raises(ValueError, match="revisions"):
            request.validate_against(revised)

    for invalid in ({"other": uuid4()}, {"pricing_rules": "bad-id"},
                    {"pricing_rules": configuration.item_ids["service_rules"]}):
        with pytest.raises(ValidationError):
            BookingRequest.from_draft(draft, replace(configuration, item_ids=configuration.item_ids | invalid))
