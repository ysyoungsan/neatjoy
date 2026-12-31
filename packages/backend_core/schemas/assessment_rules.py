"""Configurable booking and bathroom questions in the assessment_rules ContextItem."""

from collections.abc import Mapping
from math import isfinite
from typing import Self

from pydantic import Field, model_validator

from .rules import DisplayText, FactorType, MISSING, RuleCondition, RuleScalar, RuleScope, RuleValue
from .workflow import Contract, Key


class AssessmentFactor(Contract):
    key: Key
    label: DisplayText
    question: DisplayText
    scope: RuleScope
    type: FactorType
    required: bool
    options: list[Key] | MISSING = MISSING
    when: RuleCondition | MISSING = MISSING
    review_on: list[RuleScalar] | MISSING = MISSING

    @model_validator(mode="after")
    def validate_definition(self) -> Self:
        if (self.type in ("choice", "multi_choice")) != (self.options is not MISSING):
            raise ValueError("Only choice and multi_choice factors require options")
        if self.options is not MISSING and (not self.options or len(set(self.options)) != len(self.options)):
            raise ValueError("Options must be non-empty and unique")
        if self.review_on is not MISSING:
            if not self.review_on or len(set(self.review_on)) != len(self.review_on):
                raise ValueError("Review values must be non-empty and unique")
            for value in self.review_on:
                self._validate_scalar(value)
        return self

    def _validate_scalar(self, value: RuleScalar) -> None:
        match self.type:
            case "boolean":
                valid = type(value) is bool
            case "integer":
                valid = type(value) is int
            case "decimal":
                valid = type(value) is int or (type(value) is float and isfinite(value))
            case "text":
                valid = isinstance(value, str) and bool(value.strip())
            case "choice" | "multi_choice":
                valid = value in self.options
        if not valid:
            raise ValueError(f"Invalid {self.type} value for {self.key}")

    def validate_condition(self, condition: RuleCondition) -> None:
        if condition.factor != self.key:
            raise ValueError(f"Expected a condition on {self.key}")
        if (self.type == "multi_choice") != (condition.operator == "contains"):
            raise ValueError("Multi-choice conditions require contains and a single option")
        values = condition.value if isinstance(condition.value, list) else [condition.value]
        for value in values:
            self._validate_scalar(value)

    def validate_answer(self, answer: RuleValue) -> None:
        if (self.type == "multi_choice") != isinstance(answer, list):
            raise ValueError(f"Expected a list only for multi_choice answers to {self.key}")
        if isinstance(answer, list):
            for value in answer:
                self._validate_scalar(value)
            if len(set(answer)) != len(answer):
                raise ValueError(f"Duplicate selection for {self.key}")
        else:
            self._validate_scalar(answer)

    def requires_review(self, answer: RuleValue) -> bool:
        self.validate_answer(answer)
        if self.review_on is MISSING:
            return False
        if isinstance(answer, list):
            return any(value in self.review_on for value in answer)
        return answer in self.review_on


class AssessmentProfile(Contract):
    key: Key
    factors: list[Key] = Field(min_length=1)


class ScopeAssessment(Contract):
    """Only applicable answers and outstanding decisions for one booking or one bathroom."""

    answers: dict[Key, RuleValue]
    applicable: list[Key]
    inapplicable: set[Key] = Field(default_factory=set)
    missing_required: list[Key]
    review_factors: list[Key]

    @classmethod
    def evaluate(
        cls, factors: dict[str, AssessmentFactor], answers: Mapping[str, RuleValue],
        *, booking: "ScopeAssessment | None" = None,
    ) -> Self:
        """A bathroom inherits the checked booking answers, never another bathroom's answers."""
        scope = "booking" if booking is None else "bathroom"
        for key in answers:
            if key not in factors or factors[key].scope != scope:
                raise ValueError(f"Unexpected {scope} answer for {key}")

        result = cls(answers={}, applicable=[], missing_required=[], review_factors=[])
        active = {} if booking is None else booking.answers.copy()
        for key, factor in factors.items():
            if factor.scope != scope:
                continue
            answer = answers.get(key, MISSING)
            review = answer is not MISSING and factor.requires_review(answer)
            if factor.when is not MISSING:
                applies = factor.when.evaluate(active)
                if applies is not True:
                    # An unanswered prerequisite cannot rule out a pricing factor.
                    source = factor.when.factor
                    parent = booking if factors[source].scope == "booking" and booking is not None else result
                    if applies is False or source in parent.inapplicable:
                        result.inapplicable.add(key)
                    continue
            result.applicable.append(key)
            if answer is MISSING:
                if factor.required:
                    result.missing_required.append(key)
                continue
            active[key] = answer
            result.answers[key] = answer
            if review:
                result.review_factors.append(key)
        return result


class AssessmentRules(Contract):
    schema_version: int = Field(ge=1, le=1)
    profiles: list[AssessmentProfile] = Field(min_length=1)
    factors: list[AssessmentFactor] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_profiles(self) -> Self:
        if len({profile.key for profile in self.profiles}) != len(self.profiles):
            raise ValueError("Duplicate assessment profile key")
        factors = {factor.key: factor for factor in self.factors}
        if len(factors) != len(self.factors):
            raise ValueError("Duplicate assessment factor key")
        for factor in self.factors:
            if factor.when is MISSING:
                continue
            source = factors.get(factor.when.factor)
            if source is None or source is factor:
                raise ValueError(f"Invalid dependency for {factor.key}")
            if factor.scope == "booking" and source.scope == "bathroom":
                raise ValueError("Booking questions cannot depend on a bathroom")
            source.validate_condition(factor.when)

        for profile in self.profiles:
            seen = set()
            for key in profile.factors:
                if key not in factors or key in seen:
                    raise ValueError(f"Unknown or repeated factor {key} in {profile.key}")
                when = factors[key].when
                if when is not MISSING and when.factor not in seen:
                    raise ValueError(f"{when.factor} must precede {key} in {profile.key}")
                seen.add(key)
        return self

    def get_profile(self, key: str) -> AssessmentProfile | None:
        return next((profile for profile in self.profiles if profile.key == key), None)

    def factors_for(self, profile_key: str) -> dict[str, AssessmentFactor]:
        """Resolve the selected profile in question order."""
        profile = self.get_profile(profile_key)
        if profile is None:
            raise ValueError(f"Unknown assessment profile {profile_key}")
        factors = {factor.key: factor for factor in self.factors}
        return {key: factors[key] for key in profile.factors}

    def assess_scope(
        self, profile_key: str, *, booking: Mapping[str, RuleValue], bathroom: Mapping[str, RuleValue] | None = None,
    ) -> ScopeAssessment:
        """Omit bathroom for booking questions. Each bathroom sees only its own answers and the booking."""
        factors = self.factors_for(profile_key)
        checked = ScopeAssessment.evaluate(factors, booking)
        if bathroom is None:
            return checked
        return ScopeAssessment.evaluate(factors, bathroom, booking=checked)
