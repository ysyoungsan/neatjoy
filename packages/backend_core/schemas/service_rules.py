"""Service catalogue and eligibility for the service_rules ContextItem."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from .rules import MISSING
from .workflow import Contract, Key


ServiceOutcome = Literal["valid", "unsupported_service", "owner_review_required"]
DisplayText = Annotated[str, Field(pattern=r"\S")]
PositiveCount = Annotated[int, Field(ge=1)]


class ServiceArea(Contract):
    country_code: Literal["AU"]
    postcodes: list[Annotated[str, Field(pattern=r"^[0-9]{4}$")]]

    def excludes(self, country_code: str, postcode: str) -> bool:
        """An empty postcode list means coverage still needs review."""
        return country_code != self.country_code or (bool(self.postcodes) and postcode not in self.postcodes)


class ServiceFrequency(Contract):
    key: Key
    name: DisplayText
    type: Literal["once", "recurring"]
    interval_weeks: PositiveCount | MISSING = MISSING

    @model_validator(mode="after")
    def validate_interval(self) -> Self:
        if (self.type == "recurring") != (self.interval_weeks is not MISSING):
            raise ValueError("Only recurring frequencies require interval_weeks")
        return self


class ServiceEligibility(Contract):
    owner_review_required: bool
    max_bathrooms_for_auto_quote: PositiveCount | MISSING = MISSING

    @model_validator(mode="after")
    def validate_limit(self) -> Self:
        if not self.owner_review_required and self.max_bathrooms_for_auto_quote is MISSING:
            raise ValueError("Automatic quoting requires a bathroom limit")
        return self

    def requires_review(self, bathroom_count: int) -> bool:
        limit = self.max_bathrooms_for_auto_quote
        return self.owner_review_required or (limit is not MISSING and bathroom_count > limit)


class ServiceDefinition(Contract):
    key: Key
    name: DisplayText
    description: DisplayText
    inclusions: list[DisplayText]
    exclusions: list[DisplayText]
    frequencies: list[Key] = Field(min_length=1)
    assessment_profile: Key
    pricing_plan: Key
    eligibility: ServiceEligibility

    @model_validator(mode="after")
    def validate_definition(self) -> Self:
        if len(set(self.frequencies)) != len(self.frequencies):
            raise ValueError("Duplicate service frequency")
        items = [item.strip().casefold() for item in self.inclusions + self.exclusions]
        if len(set(items)) != len(items):
            raise ValueError("Service inclusions and exclusions must be distinct")
        return self


class ServiceRules(Contract):
    """Schema v2. Profile and plan references are resolved across the three rule sets."""

    schema_version: int = Field(ge=2, le=2)
    services: list[ServiceDefinition] = Field(min_length=1)
    frequencies: list[ServiceFrequency] = Field(min_length=1)
    service_area: ServiceArea

    @model_validator(mode="after")
    def validate_catalogue(self) -> Self:
        if len({service.key for service in self.services}) != len(self.services):
            raise ValueError("Duplicate service key")
        frequency_keys = {frequency.key for frequency in self.frequencies}
        if len(frequency_keys) != len(self.frequencies):
            raise ValueError("Duplicate frequency key")
        for service in self.services:
            if not frequency_keys.issuperset(service.frequencies):
                raise ValueError(f"Unknown frequency for service {service.key}")
        if len(set(self.service_area.postcodes)) != len(self.service_area.postcodes):
            raise ValueError("Duplicate service area postcode")
        return self

    def get_service(self, key: str) -> ServiceDefinition | None:
        return next((service for service in self.services if service.key == key), None)

    def assess_eligibility(
        self, *, service: str, frequency: str, bathroom_count: int, country_code: str, postcode: str,
    ) -> ServiceOutcome:
        """Check service policy only. Assessment can require further owner review."""
        if type(bathroom_count) is not int or bathroom_count < 1:
            raise ValueError("Expected a positive bathroom count")
        definition = self.get_service(service)
        if definition is None or frequency not in definition.frequencies:
            return "unsupported_service"
        if self.service_area.excludes(country_code, postcode):
            return "unsupported_service"
        if not self.service_area.postcodes or definition.eligibility.requires_review(bathroom_count):
            return "owner_review_required"
        return "valid"
