"""Combined booking configuration and the original one-off Workflow contracts."""

from dataclasses import dataclass
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from .assessment_rules import AssessmentFactor, AssessmentRules
from .booking import BookingFrequency, BookingRequest, LegacyBookingRequest
from .pricing_rules import FixedRatePlan, PricingRules as PricingPlans, Workload
from .rules import MISSING, PositiveAmount, RuleCondition, RuleScope
from .service_rules import ServiceArea, ServiceDefinition, ServiceOutcome, ServiceRules as ServiceCatalogue
from .workflow import Contract, Key


PRICING_RULES_KEY = "pricing_rules"


class BookingRules(Contract):
    """Validate the three ContextItems together, without publishing or changing them."""

    service_rules: ServiceCatalogue
    assessment_rules: AssessmentRules
    pricing_rules: PricingPlans

    @model_validator(mode="after")
    def validate_references(self) -> Self:
        frequencies = {item.key: item.type for item in self.service_rules.frequencies}
        for service in self.service_rules.services:
            for key in service.frequencies:
                if frequencies[key] != "once":
                    raise ValueError(f"Booking Workflow does not support frequency {key} for {service.key}")
            self._validate_service(service)
        return self

    def _validate_service(self, service: ServiceDefinition) -> None:
        factors = self.assessment_rules.factors_for(service.assessment_profile)
        if "bathroom_count" in factors or "frequency" in factors:
            raise ValueError("Assessment questions cannot replace bathroom_count or frequency")
        plan = self.pricing_rules.get_plan(service.pricing_plan)
        if plan is None:
            raise ValueError(f"Unknown pricing plan {service.pricing_plan} for {service.key}")

        if isinstance(plan, FixedRatePlan):
            limit = service.eligibility.max_bathrooms_for_auto_quote
            if not service.eligibility.owner_review_required:
                # Counts are unique and positive, so coverage can be checked without building a range.
                if sum(rate.bathroom_count <= limit for rate in plan.rates) != limit:
                    raise ValueError(f"Missing automatic quote rate for {service.key} in {plan.key}")
        else:
            for key, table in plan.workload.minute_adjustments.items():
                factor = self._pricing_factor(factors, key, "bathroom")
                self._validate_minutes(factor, table)

        if plan.booking is not MISSING:
            for adjustment in plan.booking.adjustments:
                if adjustment.when is not MISSING:
                    self._validate_condition(adjustment.when, service, factors)

    @staticmethod
    def _pricing_factor(factors: dict[str, AssessmentFactor], key: str, scope: RuleScope) -> AssessmentFactor:
        factor = factors.get(key)
        if factor is None or factor.scope != scope or not factor.required:
            raise ValueError(f"Pricing needs a required {scope} question for {key}")
        return factor

    @staticmethod
    def _validate_minutes(factor: AssessmentFactor, table: dict[str, int]) -> None:
        if factor.type in ("integer", "decimal"):
            for key in table:
                try:
                    value = int(key)
                except ValueError:
                    value = float(key)
                factor.validate_answer(value)
                if Workload.option_key(value) != key:
                    raise ValueError(f"Unreachable minute adjustment for {factor.key}")
            return
        if factor.type == "text":
            return  # Open-ended inputs require an exact match at quote time.

        options = (True, False) if factor.type == "boolean" else factor.options
        allowed = {Workload.option_key(option) for option in options}
        if not allowed.issuperset(table):
            raise ValueError(f"Unknown minute adjustment option for {factor.key}")
        # Review can be requested without a rate. Approval still requires an exact price.
        review = () if factor.review_on is MISSING else factor.review_on
        missing = allowed.difference(table).difference(Workload.option_key(value) for value in review)
        if missing:
            raise ValueError(f"Missing minute adjustment for {factor.key}: {sorted(missing)}")

    @classmethod
    def _validate_condition(
        cls, condition: RuleCondition, service: ServiceDefinition, factors: dict[str, AssessmentFactor],
    ) -> None:
        values = condition.value if isinstance(condition.value, list) else [condition.value]
        if condition.factor == "frequency":
            if condition.operator == "contains" or not set(values).issubset(service.frequencies):
                raise ValueError(f"Invalid frequency condition for {service.key}")
        elif condition.factor == "bathroom_count":
            if condition.operator == "contains" or any(type(value) is not int or value < 1 for value in values):
                raise ValueError("Bathroom count conditions require positive integers")
        else:
            factor = cls._pricing_factor(factors, condition.factor, "booking")
            factor.validate_condition(condition)


BOOKING_RULE_KEYS = frozenset(BookingRules.model_fields)


@dataclass(frozen=True)
class BookingConfiguration:
    """The validated rules and the exact revisions used to read them."""

    rules: BookingRules
    item_ids: dict[str, UUID]

    def assess_request(self, request: BookingRequest, *, country_code: str, postcode: str) -> ServiceOutcome:
        """Only a supported, otherwise automatic request can be escalated by assessment."""
        assessment = request.validate_against(self)
        outcome = self.rules.service_rules.assess_eligibility(
            service=request.service, frequency=request.frequency, bathroom_count=request.bathroom_count,
            country_code=country_code, postcode=postcode,
        )
        if outcome == "valid" and assessment.requires_review:
            return "owner_review_required"
        return outcome


class ServiceRules(Contract):
    """Original unversioned rules for the one-off booking Workflow."""

    frequency: BookingFrequency
    service_area: ServiceArea
    automatic_quote_services: list[Key]
    review_only_services: list[Key]
    max_bathrooms_for_auto_quote: int = Field(ge=1)
    review_if_condition_flags_present: bool

    @model_validator(mode="after")
    def validate_services(self):
        services = self.automatic_quote_services + self.review_only_services
        if len(set(services)) != len(services):
            raise ValueError("Each service must appear only once")
        return self

    def assess_request(
        self, request: LegacyBookingRequest, *, country_code: str, postcode: str,
    ) -> ServiceOutcome:
        """Distinguish confirmed exclusions from requests that need a person."""
        area = self.service_area
        if (
            request.frequency != self.frequency
            or area.excludes(country_code, postcode)
            or request.service not in self.automatic_quote_services + self.review_only_services
        ):
            return "unsupported_service"
        if (
            not area.postcodes
            or request.service in self.review_only_services
            or request.bathroom_count > self.max_bathrooms_for_auto_quote
            or (self.review_if_condition_flags_present and request.condition_flags)
        ):
            return "owner_review_required"
        return "valid"


class PricingRate(Contract):
    service: Key
    bathroom_count: int = Field(ge=1)
    total_minor: PositiveAmount
    estimated_duration_minutes: int | None = Field(default=None, gt=0)


class PricingRules(Contract):
    """Original unversioned prices for the one-off booking Workflow."""

    currency: Literal["AUD"]
    rates: list[PricingRate] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_rates(self):
        if len({(rate.service, rate.bathroom_count) for rate in self.rates}) != len(self.rates):
            raise ValueError("Duplicate service and bathroom count")
        return self

    def rate_for(self, service: str, bathroom_count: int) -> PricingRate:
        """Use only an exact match from this Job's pinned rates."""
        if type(bathroom_count) is int:
            for rate in self.rates:
                if rate.service == service and rate.bathroom_count == bathroom_count:
                    return rate
        raise LookupError("No exact booking rate")
