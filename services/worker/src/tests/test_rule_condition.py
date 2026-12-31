"""Shared booking rules must behave the same for JSON and database values."""

import json

import pytest
from pydantic import ValidationError

from backend_core.schemas.rules import RuleCondition


@pytest.mark.parametrize("operator, value, match, miss", [
    ("equals", False, False, True),
    ("not_equals", "heavy", "light", "heavy"),
    ("in", ["heavy", "unsure"], "unsure", "light"),
    ("contains", "glass", ["glass", "tile"], ["glass_door"]),
    ("gt", 2, 2.5, 2),
    ("gte", 2, 2, 1),
    ("lt", 2.5, 2, 2.5),
    ("lte", 2.5, 2.5, 3),
])
def test_condition_round_trip_and_missing_answer(operator, value, match, miss):
    data = {"factor": "answer", "operator": operator, "value": value}
    condition = RuleCondition.model_validate_json(json.dumps(data))
    assert condition == RuleCondition.model_validate(data)
    assert condition.model_dump(mode="json") == data
    assert condition.evaluate({"answer": match}) is True
    assert condition.evaluate({"answer": miss}) is False
    assert condition.evaluate({"another_answer": match}) is None


def test_each_bathroom_is_evaluated_independently():
    question = RuleCondition(factor="has_screen", operator="equals", value=True)
    review = RuleCondition(factor="condition", operator="in", value=["heavy", "unsure"])
    main = {"has_screen": True, "condition": "heavy"}
    ensuite = {"has_screen": False}

    assert question.evaluate(main) is True
    assert question.evaluate(ensuite) is False
    assert review.evaluate(main) is True
    assert review.evaluate(ensuite) is None


def test_empty_selection_and_zero_are_known_answers():
    assert RuleCondition(factor="features", operator="contains", value="bath").evaluate({"features": []}) is False
    assert RuleCondition(factor="count", operator="gte", value=0).evaluate({"count": 0}) is True


@pytest.mark.parametrize("change", [
    {"factor": "invalid key"}, {"operator": "unknown"}, {"extra": True},
    {"value": None}, {"value": "  "}, {"value": {}}, {"value": [1]},
    {"value": float("nan")}, {"value": float("inf")},
    {"operator": "in", "value": "heavy"}, {"operator": "in", "value": []},
    {"operator": "in", "value": [1, True]}, {"operator": "in", "value": ["x", "x"]},
    {"operator": "in", "value": [["nested"]]}, {"operator": "contains", "value": ["x"]},
    {"operator": "gt", "value": True}, {"operator": "lte", "value": "10"},
])
def test_invalid_configuration_is_rejected(change):
    data = {"factor": "count", "operator": "equals", "value": 1}
    with pytest.raises(ValidationError):
        RuleCondition.model_validate(data | change)


@pytest.mark.parametrize("operator, value, answer", [
    ("equals", 1, True), ("not_equals", False, 0), ("in", [0, 1], False),
    ("equals", "heavy", None), ("equals", 2, [2]), ("gte", 1, "2"),
    ("lt", 1, float("nan")), ("gt", 0, float("inf")),
    ("contains", "glass", "glass_door"), ("contains", "glass", ["glass", 1]),
])
def test_incompatible_answers_cannot_trigger_rules(operator, value, answer):
    condition = RuleCondition(factor="answer", operator=operator, value=value)
    with pytest.raises(ValueError):
        condition.evaluate({"answer": answer})
