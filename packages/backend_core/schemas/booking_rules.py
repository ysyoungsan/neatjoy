"""Pinned ContextItem content for the one-off prepare_quote Workflow."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from .booking import BookingFrequency, BookingRequest
from .workflow import Contract, Key


PRICING_RULES_KEY = "pricing_rules"


class ServiceArea(Contract):
    country_code: Literal["AU"]
    postcodes: list[Annotated[str, Field(pattern=r"^[0-9]{4}$")]]


class ServiceRules(Contract):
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
        self, request: BookingRequest, *, country_code: str, postcode: str,
    ) -> Literal["valid", "unsupported_service", "owner_review_required"]:
        """Distinguish confirmed exclusions from requests that need a person."""
        area = self.service_area
        if (
            request.frequency != self.frequency
            or country_code != area.country_code
            or (area.postcodes and postcode not in area.postcodes)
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
    total_minor: int = Field(gt=0, le=2_147_483_647)  # PostgreSQL integer in quotes.total_minor
    estimated_duration_minutes: int | None = Field(default=None, gt=0)


class PricingRules(Contract):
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
