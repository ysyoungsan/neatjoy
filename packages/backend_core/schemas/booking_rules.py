"""Pinned ContextItem content for the one-off prepare_quote Workflow."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from .workflow import Contract, Key


class ServiceArea(Contract):
    country_code: Literal["AU"]
    postcodes: list[Annotated[str, Field(pattern=r"^[0-9]{4}$")]]


class ServiceRules(Contract):
    frequency: Literal["one_off"]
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

    def allows_automatic_quote(
        self, *, frequency: str, service: str, bathroom_count: int, condition_flags: list[str],
        country_code: str, postcode: str,
    ) -> bool:
        """An empty coverage list permits no automatic quotes."""
        return (
            frequency == self.frequency
            and country_code == self.service_area.country_code
            and postcode in self.service_area.postcodes
            and service in self.automatic_quote_services
            and type(bathroom_count) is int
            and 1 <= bathroom_count <= self.max_bathrooms_for_auto_quote
            and (not self.review_if_condition_flags_present or condition_flags == [])
        )


class PricingRate(Contract):
    service: Key
    bathroom_count: int = Field(ge=1)
    total_minor: int = Field(gt=0)
    estimated_duration_minutes: int | None = Field(default=None, gt=0, exclude_if=lambda v: v is None)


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
