"""Calculate a booking price using only the confirmed configuration and answers."""

from fractions import Fraction

from backend_core.schemas.assessment import AssessmentResult
from backend_core.schemas.booking import BookingRequest
from backend_core.schemas.booking_rules import BookingConfiguration
from backend_core.schemas.pricing_result import AppliedAdjustment, BathroomPrice, PricingResult
from backend_core.schemas.pricing_rules import (
    BookingAdjustment, FixedRatePlan, PricingConstraints, RoundingMode, WorkloadPlan,
)
from backend_core.schemas.rules import MAX_AMOUNT_MINOR, MISSING


class PricingService:
    def __init__(self, configuration: BookingConfiguration):
        self._configuration = configuration

    def calculate(self, request: BookingRequest) -> PricingResult:
        """Calculate an internal estimate. Eligibility and approval belong to the booking Workflow."""
        checked = request.validate_against(self._configuration)
        rules = self._configuration.rules
        service = rules.service_rules.get_service(request.service)
        if service is None:
            raise LookupError(f"Unknown service {request.service}")
        plan = rules.pricing_rules.get_plan(service.pricing_plan)
        if plan is None:
            raise LookupError(f"Unknown pricing plan {service.pricing_plan}")

        if isinstance(plan, FixedRatePlan):
            rate = plan.rate_for(request.bathroom_count)
            bathrooms = []
            subtotal = rate.total_minor
            duration = rate.estimated_duration_minutes
        else:
            bathrooms = self._price_bathrooms(plan, checked)
            subtotal = sum(room.amount_minor for room in bathrooms)
            duration = sum(room.estimated_minutes for room in bathrooms)

        applicable = []
        if plan.booking is not MISSING:
            factors = checked.assessment.booking | {
                "frequency": request.frequency, "bathroom_count": request.bathroom_count,
            }
            applicable = plan.booking.applicable_adjustments(factors, inapplicable=checked.inapplicable_booking)
            if duration is not MISSING:
                duration += plan.booking.setup_minutes

        constraints = plan.constraints
        total, adjustments = self._apply_adjustments(subtotal, applicable, constraints)
        rounded = total
        minimum_adjustment = 0
        if constraints is not MISSING:
            rounded = self._round(total, constraints.rounding_mode, constraints.rounding_minor)
            # Apply the floor last so rounding down cannot undercut the minimum.
            if constraints.minimum_total_minor is not MISSING:
                minimum_adjustment = max(0, constraints.minimum_total_minor - rounded)

        return PricingResult(
            currency=rules.pricing_rules.currency, bathrooms=bathrooms, subtotal_minor=subtotal,
            adjustments=adjustments, rounding_adjustment_minor=rounded - total,
            minimum_adjustment_minor=minimum_adjustment, total_minor=rounded + minimum_adjustment,
            estimated_duration_minutes=duration,
        )

    def _price_bathrooms(self, plan: WorkloadPlan, checked: AssessmentResult) -> list[BathroomPrice]:
        prices = []
        for index, room in enumerate(checked.assessment.bathrooms):
            minutes = plan.workload.minutes_for(room.answers, inapplicable=checked.inapplicable_bathrooms[index])
            cost = Fraction(minutes * plan.bathroom_pricing.hourly_rate_minor, 60)
            prices.append(BathroomPrice(
                index=index, estimated_minutes=minutes, amount_minor=self._round(cost, plan.constraints.rounding_mode),
            ))
        return prices

    def _apply_adjustments(
        self, total: int, items: list[BookingAdjustment], constraints: PricingConstraints | MISSING,
    ) -> tuple[int, list[AppliedAdjustment]]:
        applied = []
        for item in items:
            updated = self._adjust(total, item, constraints)
            if not 0 < updated <= MAX_AMOUNT_MINOR:
                raise ValueError(f"Invalid booking total after adjustment {item.key}")
            applied.append(AppliedAdjustment(key=item.key, amount_minor=updated - total))
            total = updated
        return total, applied

    def _adjust(self, total: int, item: BookingAdjustment, constraints: PricingConstraints | MISSING) -> int:
        if item.amount_minor is not MISSING:
            return total + item.amount_minor
        if constraints is MISSING:
            raise ValueError("Fractional adjustments require explicit rounding")
        if item.percentage is not MISSING:
            factor = 1 + Fraction(item.percentage) / 100
        else:
            factor = Fraction(item.multiplier)
        return self._round(total * factor, constraints.rounding_mode)

    @staticmethod
    def _round(amount: int | Fraction, mode: RoundingMode, increment: int = 1) -> int:
        """Round exact positive amounts to cents, or to the final booking increment."""
        units, remainder = divmod(amount, increment)
        if (mode == "up" and remainder) or (mode == "half_up" and remainder * 2 >= increment):
            units += 1
        return units * increment
