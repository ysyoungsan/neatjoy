"""Synthetic assessment profiles shared by the API and Worker."""

import json

import pytest
from pydantic import ValidationError

from backend_core.schemas.assessment_rules import AssessmentRules


@pytest.fixture
def assessment_data():
    return {
        "schema_version": 1,
        "profiles": [
            {"key": "bathroom_assessment", "factors": ["access", "screen", "buildup", "details"]},
            {"key": "short_assessment", "factors": ["screen", "buildup"]},
        ],
        "factors": [
            {
                "key": "access", "label": "Access", "question": "Is access restricted?",
                "scope": "booking", "type": "boolean", "required": True, "review_on": [True],
            },
            {
                "key": "screen", "label": "Screen", "question": "Is there a shower screen?",
                "scope": "bathroom", "type": "boolean", "required": True,
            },
            {
                "key": "buildup", "label": "Buildup", "question": "How much buildup is on the screen?",
                "scope": "bathroom", "type": "choice", "required": True,
                "options": ["light", "heavy", "unsure"], "review_on": ["heavy", "unsure"],
                "when": {"factor": "screen", "operator": "equals", "value": True},
            },
            {
                "key": "details", "label": "Details", "question": "What else should we know?",
                "scope": "bathroom", "type": "text", "required": False,
                "when": {"factor": "buildup", "operator": "not_equals", "value": "light"},
            },
        ],
    }


def test_profiles_reuse_factors_and_round_trip_without_defaults(assessment_data):
    assessment_data["factors"].reverse()  # The profile determines question order.
    rules = AssessmentRules.model_validate_json(json.dumps(assessment_data))
    assert rules == AssessmentRules.model_validate(assessment_data)
    assert rules.model_dump(mode="json") == assessment_data
    assert rules.get_profile("short_assessment").factors == ["screen", "buildup"]
    assert list(rules.factors_for("short_assessment")) == ["screen", "buildup"]
    assert rules.get_profile("missing") is None
    assert rules.assess_scope("short_assessment", booking={}, bathroom={}).missing_required == ["screen"]


def test_profile_limits_which_questions_can_be_answered(assessment_data):
    rules = AssessmentRules.model_validate(assessment_data)
    with pytest.raises(ValueError, match="Unknown assessment profile"):
        rules.assess_scope("unknown", booking={})
    with pytest.raises(ValueError, match="Unexpected booking answer"):
        rules.assess_scope("short_assessment", booking={"access": True})


def test_booking_and_individual_bathrooms_have_separate_results(assessment_data):
    rules = AssessmentRules.model_validate(assessment_data)
    profile = "bathroom_assessment"
    booking = {"access": True}
    assert rules.assess_scope(profile, booking={}).missing_required == ["access"]
    assert rules.assess_scope(profile, booking=booking).review_factors == ["access"]

    main = rules.assess_scope(profile, booking=booking, bathroom={"screen": True, "buildup": "unsure"})
    assert main.answers == {"screen": True, "buildup": "unsure"}
    assert main.review_factors == ["buildup"]
    assert main.missing_required == []

    ensuite = rules.assess_scope(profile, booking=booking, bathroom={"screen": True})
    assert ensuite.missing_required == ["buildup"]
    assert ensuite.review_factors == []
    assert ensuite.answers == {"screen": True}


def test_corrections_exclude_stale_follow_ups_and_review_reasons(assessment_data):
    rules = AssessmentRules.model_validate(assessment_data)
    answers = {"screen": True, "buildup": "heavy", "details": "Staining"}
    result = rules.assess_scope("bathroom_assessment", booking={}, bathroom=answers)
    assert result.answers == answers
    assert result.review_factors == ["buildup"]

    answers["screen"] = False
    corrected = rules.assess_scope("bathroom_assessment", booking={}, bathroom=answers)
    assert corrected.answers == {"screen": False}
    assert corrected.missing_required == corrected.review_factors == []
    del answers["screen"]
    unknown = rules.assess_scope("bathroom_assessment", booking={}, bathroom=answers)
    assert unknown.answers == {}
    assert unknown.missing_required == ["screen"]
    assert unknown.review_factors == []


def test_booking_answer_can_control_a_bathroom_question(assessment_data):
    assessment_data["factors"][-1].update(
        required=True, when={"factor": "access", "operator": "not_equals", "value": False},
    )
    rules = AssessmentRules.model_validate(assessment_data)
    for booking in ({}, {"access": False}):
        result = rules.assess_scope("bathroom_assessment", booking=booking, bathroom={})
        assert result.missing_required == ["screen"]
    result = rules.assess_scope("bathroom_assessment", booking={"access": True}, bathroom={})
    assert result.missing_required == ["screen", "details"]


@pytest.mark.parametrize("definition, operator, operand, answer, review", [
    ({"type": "integer", "review_on": [0]}, "lte", 0, 0, True),
    ({"type": "decimal", "review_on": [2.5]}, "gt", 1.5, 2, False),
    ({"type": "choice", "options": ["a", "b"]}, "in", ["a", "b"], "b", False),
    ({"type": "multi_choice", "options": ["a", "b"], "review_on": ["b"]}, "contains", "a", ["a", "b"], True),
])
def test_typed_questions_and_configurable_review(assessment_data, definition, operator, operand, answer, review):
    assessment_data["factors"][1].update(definition)
    assessment_data["factors"][2]["when"].update(operator=operator, value=operand)
    rules = AssessmentRules.model_validate(assessment_data)
    result = rules.assess_scope("short_assessment", booking={}, bathroom={"screen": answer})
    assert result.answers == {"screen": answer}
    assert result.missing_required == ["buildup"]
    assert result.review_factors == (["screen"] if review else [])
    if definition["type"] == "multi_choice":
        empty = rules.assess_scope("short_assessment", booking={}, bathroom={"screen": []})
        assert empty.answers == {"screen": []}
        assert empty.missing_required == empty.review_factors == []


@pytest.mark.parametrize("change", [
    {"schema_version": True}, {"schema_version": 1.0}, {"schema_version": 2},
    {"profiles": []}, {"factors": []}, {"unexpected": "field"},
])
def test_invalid_schema(assessment_data, change):
    with pytest.raises(ValidationError):
        AssessmentRules.model_validate(assessment_data | change)


@pytest.mark.parametrize("collection", ["profiles", "factors"])
def test_duplicate_keys(assessment_data, collection):
    assessment_data[collection].append(assessment_data[collection][0])
    with pytest.raises(ValidationError, match="Duplicate"):
        AssessmentRules.model_validate(assessment_data)


@pytest.mark.parametrize("keys", [
    [], ["unknown"], ["screen", "screen"], ["buildup"], ["buildup", "screen"],
])
def test_invalid_profile_questions(assessment_data, keys):
    assessment_data["profiles"][1]["factors"] = keys
    with pytest.raises(ValidationError):
        AssessmentRules.model_validate(assessment_data)


@pytest.mark.parametrize("change", [
    {"type": "unknown"}, {"scope": "house"}, {"label": ""}, {"question": " "}, {"required": 1},
    {"options": None}, {"options": []}, {"options": ["heavy", "heavy"]}, {"type": "text"},
    {"review_on": None}, {"review_on": []}, {"review_on": ["other"]}, {"review_on": ["heavy", "heavy"]},
    {"when": None}, {"scope": "booking"}, {"extra": True},
])
def test_invalid_factor_configuration(assessment_data, change):
    assessment_data["factors"][2].update(change)
    with pytest.raises(ValidationError):
        AssessmentRules.model_validate(assessment_data)


@pytest.mark.parametrize("factor, operator, value", [
    ("unknown", "equals", True), ("screen", "equals", 1), ("screen", "contains", True),
    ("buildup", "equals", "heavy"), ("details", "equals", "answer"),
])
def test_unknown_incompatible_or_cyclic_conditions(assessment_data, factor, operator, value):
    assessment_data["factors"][2]["when"].update(factor=factor, operator=operator, value=value)
    with pytest.raises(ValidationError):
        AssessmentRules.model_validate(assessment_data)


@pytest.mark.parametrize("operator, value", [("equals", "other"), ("in", ["light", "other"])])
def test_conditions_must_use_configured_choices(assessment_data, operator, value):
    assessment_data["factors"][-1]["when"].update(operator=operator, value=value)
    with pytest.raises(ValidationError):
        AssessmentRules.model_validate(assessment_data)


def test_boolean_review_never_accepts_a_numeric_answer_or_trigger(assessment_data):
    rules = AssessmentRules.model_validate(assessment_data)
    with pytest.raises(ValueError):
        rules.factors_for("bathroom_assessment")["access"].requires_review(1)
    assessment_data["factors"][0]["review_on"] = [1]
    with pytest.raises(ValidationError):
        AssessmentRules.model_validate(assessment_data)


@pytest.mark.parametrize("booking, bathroom", [
    ({"screen": True}, {}), ({}, {"access": True}), ({}, {"unknown": "value"}),
    ({"access": None}, {}), ({}, {"screen": 0}), ({}, {"screen": True, "buildup": "other"}),
    ({}, {"screen": True, "buildup": "heavy", "details": " "}),
])
def test_invalid_or_wrong_scope_answers(assessment_data, booking, bathroom):
    rules = AssessmentRules.model_validate(assessment_data)
    with pytest.raises(ValueError):
        rules.assess_scope("bathroom_assessment", booking=booking, bathroom=bathroom)


@pytest.mark.parametrize("kind, answer", [
    ("integer", True), ("integer", 1.0), ("decimal", False), ("decimal", float("nan")),
    ("decimal", float("inf")), ("choice", ["light"]), ("multi_choice", "light"),
    ("multi_choice", ["light", "light"]), ("multi_choice", ["invalid"]),
])
def test_answers_are_never_coerced(assessment_data, kind, answer):
    assessment_data["factors"][0].update(type=kind, review_on=[1])
    if kind in ("choice", "multi_choice"):
        assessment_data["factors"][0].update(options=["light"], review_on=["light"])
    rules = AssessmentRules.model_validate(assessment_data)
    with pytest.raises(ValueError):
        rules.assess_scope("bathroom_assessment", booking={"access": answer})
