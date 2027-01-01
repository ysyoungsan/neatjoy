"""Versioned pricing plans for the pricing_rules ContextItem."""

from collections.abc import Mapping, Set
from decimal import Decimal
from math import isfinite
from typing import Annotated, Literal, Self

from pydantic import Field, SerializeAsAny, model_validator

from .rules import MAX_AMOUNT_MINOR, MISSING, PositiveAmount, PositiveCount, RuleCondition, RuleScalar, RuleValue
from .workflow import Contract, Key


DecimalText = Annotated[str, Field(pattern=r"^-?[0-9]+(\.[0-9]+)?$")]
Currency = Literal["AUD"]
RoundingMode = Literal["half_up", "up", "down"]
SignedAmount = Annotated[int, Field(ge=-MAX_AMOUNT_MINOR, le=MAX_AMOUNT_MINOR)]
MinuteTable = Annotated[dict[Annotated[str, Field(pattern=r"^\S+$")], int], Field(min_length=1)]


class BookingAdjustment(Contract):
    """Apply one operation to the running booking total. Decimal strings preserve exact inputs."""

    key: Key
    when: RuleCondition | MISSING = MISSING
    amount_minor: SignedAmount | MISSING = MISSING
    percentage: DecimalText | MISSING = MISSING
    multiplier: DecimalText | MISSING = MISSING

    @model_validator(mode="after")
    def validate_operation(self) -> Self:
        operands = (self.amount_minor, self.percentage, self.multiplier)
        if sum(value is not MISSING for value in operands) != 1:
            raise ValueError("Choose exactly one of amount_minor, percentage or multiplier")
        if self.percentage is not MISSING and Decimal(self.percentage) <= -100:
            raise ValueError("Percentage must leave a positive amount")
        if self.multiplier is not MISSING and Decimal(self.multiplier) <= 0:
            raise ValueError("Multiplier must be positive")
        return self

    def applies_to(self, factors: Mapping[str, RuleValue]) -> bool:
        if self.when is MISSING:
            return True
        result = self.when.evaluate(factors)
        if result is None:
            raise LookupError(f"Missing pricing factor {self.when.factor}")
        return result


class BookingPricing(Contract):
    setup_minutes: int = Field(ge=0)
    adjustments: list[BookingAdjustment]

    @model_validator(mode="after")
    def validate_adjustments(self) -> Self:
        if len({item.key for item in self.adjustments}) != len(self.adjustments):
            raise ValueError("Duplicate booking adjustment key")
        return self

    def applicable_adjustments(
        self, factors: Mapping[str, RuleValue], *, inapplicable: Set[str] = frozenset(),
    ) -> list[BookingAdjustment]:
        """Only the assessment can explicitly rule out a conditional factor."""
        selected = []
        for item in self.adjustments:
            if item.when is not MISSING and item.when.factor in inapplicable:
                continue
            if item.applies_to(factors):
                selected.append(item)
        return selected


class PricingConstraints(Contract):
    minimum_total_minor: PositiveAmount | MISSING = MISSING
    rounding_minor: PositiveAmount
    rounding_mode: RoundingMode


class FixedRate(Contract):
    bathroom_count: PositiveCount
    total_minor: PositiveAmount
    estimated_duration_minutes: PositiveCount | MISSING = MISSING


class FixedRatePlan(Contract):
    """The service selects the plan. The bathroom count selects one exact booking rate."""

    key: Key
    method: Literal["fixed_rate"]
    rates: list[FixedRate] = Field(min_length=1)
    booking: BookingPricing | MISSING = MISSING
    constraints: PricingConstraints | MISSING = MISSING

    @model_validator(mode="after")
    def validate_rates(self) -> Self:
        if len({rate.bathroom_count for rate in self.rates}) != len(self.rates):
            raise ValueError("Duplicate bathroom count in fixed rates")
        if self.booking is not MISSING and self.constraints is MISSING:
            if any(item.amount_minor is MISSING for item in self.booking.adjustments):
                raise ValueError("Percentage and multiplier adjustments require explicit rounding")
        return self

    def rate_for(self, bathroom_count: int) -> FixedRate:
        if type(bathroom_count) is int:
            for rate in self.rates:
                if rate.bathroom_count == bathroom_count:
                    return rate
        raise LookupError(f"No exact rate in {self.key}")


class Workload(Contract):
    base_minutes: PositiveCount
    minute_adjustments: dict[Key, MinuteTable]

    @staticmethod
    def option_key(value: RuleScalar) -> str:
        # JSON object keys are strings, including the boolean options "true" and "false".
        if type(value) is bool:
            return "true" if value else "false"
        if type(value) is int or (type(value) is float and isfinite(value)):
            return str(value)
        if isinstance(value, str) and value.strip():
            return value
        raise ValueError("Invalid workload answer")

    def minutes_for(self, answers: Mapping[str, RuleValue], *, inapplicable: Set[str] = frozenset()) -> int:
        """Estimate one bathroom from validated answers, independently of the hourly rate."""
        minutes = self.base_minutes
        for factor, table in self.minute_adjustments.items():
            if factor in inapplicable:
                continue
            if factor not in answers:
                raise LookupError(f"Missing workload factor {factor}")
            answer = answers[factor]
            selections = answer if isinstance(answer, list) else [answer]
            keys = [self.option_key(value) for value in selections]
            if len(set(keys)) != len(keys):
                raise ValueError(f"Duplicate selection for {factor}")
            for key in keys:
                if key not in table:
                    raise LookupError(f"No minute adjustment for {factor}")
                minutes += table[key]
        if minutes <= 0:
            raise ValueError("Estimated workload must be positive")
        return minutes


class BathroomPricing(Contract):
    hourly_rate_minor: PositiveAmount


class WorkloadPlan(Contract):
    key: Key
    method: Literal["workload"]
    workload: Workload
    bathroom_pricing: BathroomPricing
    booking: BookingPricing
    constraints: PricingConstraints


PricingPlan = Annotated[FixedRatePlan | WorkloadPlan, Field(discriminator="method")]


class PricingRules(Contract):
    """Schema v2. The service catalogue selects a plan by its stable key."""

    schema_version: int = Field(ge=2, le=2)
    currency: Currency
    # Use the selected plan's serializer. Pydantic 2.12 miscounts omitted fields inside unions.
    plans: list[SerializeAsAny[PricingPlan]] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_plans(self) -> Self:
        if len({plan.key for plan in self.plans}) != len(self.plans):
            raise ValueError("Duplicate pricing plan key")
        return self

    def get_plan(self, key: str) -> PricingPlan | None:
        return next((plan for plan in self.plans if plan.key == key), None)
