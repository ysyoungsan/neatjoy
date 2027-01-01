"""Internal calculation breakdown. All monetary amounts are in minor units."""

from pydantic import Field

from .assessment import BathroomIndex
from .pricing_rules import Currency, SignedAmount
from .rules import MISSING, PositiveAmount, PositiveCount
from .workflow import Contract, Key


class BathroomPrice(Contract):
    index: BathroomIndex
    estimated_minutes: PositiveCount
    amount_minor: PositiveAmount


class AppliedAdjustment(Contract):
    key: Key
    amount_minor: SignedAmount


class PricingResult(Contract):
    currency: Currency
    bathrooms: list[BathroomPrice]
    subtotal_minor: PositiveAmount
    adjustments: list[AppliedAdjustment]
    rounding_adjustment_minor: SignedAmount = Field(default=0, exclude_if=lambda amount: amount == 0)
    minimum_adjustment_minor: SignedAmount = Field(default=0, ge=0, exclude_if=lambda amount: amount == 0)
    total_minor: PositiveAmount
    estimated_duration_minutes: PositiveCount | MISSING = MISSING
