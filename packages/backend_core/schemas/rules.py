"""Shared conditions for booking questions, owner review and pricing."""

from collections.abc import Mapping
from math import isfinite
from operator import ge, gt, le, lt
from typing import Annotated, Literal, Self

from pydantic import ConfigDict, Field, model_validator

try:
    from pydantic import MISSING
except ImportError:  # The Worker still uses Pydantic 2.12.
    from pydantic.experimental.missing_sentinel import MISSING

from .workflow import Contract, Key


DisplayText = Annotated[str, Field(pattern=r"\S")]
PositiveCount = Annotated[int, Field(ge=1)]
MAX_AMOUNT_MINOR = 2_147_483_647  # PostgreSQL integer in quotes.total_minor
PositiveAmount = Annotated[int, Field(gt=0, le=MAX_AMOUNT_MINOR)]
RuleScope = Literal["booking", "bathroom"]
FactorType = Literal["boolean", "integer", "decimal", "choice", "multi_choice", "text"]
RuleOperator = Literal["equals", "not_equals", "in", "contains", "gt", "gte", "lt", "lte"]
RuleScalar = bool | int | float | str
RuleValue = RuleScalar | list[RuleScalar]

_NUMERIC_COMPARISONS = {"gt": gt, "gte": ge, "lt": lt, "lte": le}


class RuleCondition(Contract):
    """Compare one factor in the booking or bathroom supplied by the caller."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    factor: Key
    operator: RuleOperator
    value: RuleValue

    @staticmethod
    def _kind(value: object) -> str:
        # JSON booleans must never compare as the numbers 0 and 1.
        if type(value) is bool:
            return "boolean"
        if type(value) is int or (type(value) is float and isfinite(value)):
            return "number"
        if isinstance(value, str) and value.strip():
            return "text"
        raise ValueError("Expected a boolean, finite number or non-blank text")

    @model_validator(mode="after")
    def validate_operand(self) -> Self:
        if self.operator == "in":
            if not isinstance(self.value, list) or not self.value:
                raise ValueError("in requires a non-empty list")
            if len({self._kind(item) for item in self.value}) != 1:
                raise ValueError("in requires values of the same kind")
            if len(set(self.value)) != len(self.value):
                raise ValueError("Duplicate values in condition")
            return self

        if isinstance(self.value, list):
            raise ValueError("Only in accepts a list operand")
        kind = self._kind(self.value)
        if self.operator in _NUMERIC_COMPARISONS and kind != "number":
            raise ValueError("Ordered comparisons require a number")
        return self

    @classmethod
    def _contains(cls, choices: RuleValue, selected: RuleValue) -> bool:
        if not isinstance(choices, list):
            raise ValueError("Membership requires a list of choices")
        kind = cls._kind(selected)
        if any(cls._kind(item) != kind for item in choices):
            raise ValueError("Selection and choices have incompatible types")
        return selected in choices

    def evaluate(self, factors: Mapping[str, RuleValue]) -> bool | None:
        """An omitted answer is unknown (None). Invalid answers raise ValueError."""
        if self.factor not in factors:
            return None

        actual = factors[self.factor]
        if self.operator == "in":
            return self._contains(self.value, actual)
        if self.operator == "contains":
            return self._contains(actual, self.value)

        if self._kind(actual) != self._kind(self.value):
            raise ValueError("Factor and condition have incompatible types")
        if self.operator == "equals":
            return actual == self.value
        if self.operator == "not_equals":
            return actual != self.value
        return _NUMERIC_COMPARISONS[self.operator](actual, self.value)
