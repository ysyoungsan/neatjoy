"""Customer-supplied booking drafts and versioned Ticket requests."""

from datetime import date
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import Field, SerializeAsAny, TypeAdapter, field_validator, model_validator

from backend_core.services.assessment_service import AssessmentService

from .assessment import AssessmentResult, BathroomAssessment, BookingAssessment
from .rules import MISSING, PositiveCount
from .state import RecordId
from .workflow import Contract, Key

if TYPE_CHECKING:
    from .booking_rules import BookingConfiguration, BookingRules


VALIDATE_REQUEST_HANDLER = "validate_request"
GENERATE_QUOTE_HANDLER = "generate_quote"
QUOTE_APPROVAL_HANDLER = "request_quote_approval"
OWNER_APPROVAL_HANDLER = "request_owner_approval"
OWNER_APPROVAL_OUTPUT = "owner_approval"
BookingFrequency = Literal["one_off"]
ConditionFlag = Literal[
    "heavy_buildup", "oversized_bathroom", "fragile_surfaces",
    "hazardous_conditions", "other", "unsure",
]


class BookingPreferences(Contract):
    # Omitted preferences stay absent from JSON. Explicit null is invalid.
    preferred_date: date | MISSING = MISSING
    preferred_time: Literal["morning", "afternoon"] | MISSING = MISSING
    access_notes: Annotated[str, Field(min_length=1, max_length=500, pattern=r"\S")] | MISSING = MISSING

    @field_validator("preferred_date", mode="before")
    @classmethod
    def parse_date(cls, value: object) -> date:
        if not isinstance(value, str):
            raise ValueError("Expected a YYYY-MM-DD date")
        day = date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError("Expected a YYYY-MM-DD date")
        return day


class LegacyBookingRequest(BookingPreferences):
    """Original request used by the one-off prepare_quote Workflow."""

    schema_version: int = Field(ge=1, le=1)
    frequency: BookingFrequency
    service: Literal["regular_bathroom_cleaning", "deep_bathroom_cleaning", "shower_only"]
    bathroom_count: PositiveCount
    condition_flags: list[ConditionFlag] = Field(json_schema_extra={"uniqueItems": True})

    @field_validator("condition_flags")
    @classmethod
    def unique_flags(cls, flags: list[ConditionFlag]) -> list[ConditionFlag]:
        if len(set(flags)) != len(flags):
            raise ValueError("Duplicate condition flag")
        return flags


class BookingDraft(BookingPreferences):
    """Partial customer input. Identity, property and configuration IDs come from the backend."""

    service: Key | MISSING = MISSING
    frequency: Key | MISSING = MISSING
    bathroom_count: PositiveCount | MISSING = MISSING
    # Use the assessment serializer. Pydantic 2.12 miscounts omitted labels inside unions.
    assessment: SerializeAsAny[BookingAssessment | MISSING] = MISSING

    @model_validator(mode="after")
    def validate_count(self) -> Self:
        if self.bathroom_count is not MISSING and self.assessment is not MISSING:
            if len(self.assessment.bathrooms) > self.bathroom_count:
                raise ValueError("More bathrooms supplied than requested")
        return self

    def assess(self, rules: "BookingRules", *, complete: bool = False) -> AssessmentResult | None:
        """A service selection determines which questions apply."""
        catalogue = rules.service_rules
        if self.service is MISSING:
            if complete:
                raise ValueError("A service is required")
            if self.frequency is not MISSING and not any(
                self.frequency in service.frequencies for service in catalogue.services
            ):
                raise ValueError("Unsupported frequency")
            return None
        service = catalogue.get_service(self.service)
        if service is None:
            raise ValueError("Unsupported service")
        if (complete or self.frequency is not MISSING) and self.frequency not in service.frequencies:
            raise ValueError("Missing or unsupported service frequency")
        evaluator = AssessmentService(rules.assessment_rules, service.assessment_profile)
        result = evaluator.evaluate(
            BookingAssessment() if self.assessment is MISSING else self.assessment,
            bathroom_count=None if self.bathroom_count is MISSING else self.bathroom_count,
        )
        if complete and not result.complete:
            raise ValueError("Incomplete booking assessment")
        return result

    def validate_against(self, rules: "BookingRules", *, complete: bool = False) -> Self:
        """Check a draft and remove obsolete answers without changing the original."""
        result = self.assess(rules, complete=complete)
        if result is None or self.assessment is MISSING:
            return self
        return self.model_copy(update={"assessment": result.assessment})


class BookingRuleReferences(Contract):
    service_rules: RecordId
    assessment_rules: RecordId
    pricing_rules: RecordId

    @model_validator(mode="after")
    def validate_ids(self) -> Self:
        if len({self.service_rules, self.assessment_rules, self.pricing_rules}) != 3:
            raise ValueError("Each rule set requires a distinct ContextItem ID")
        return self


class BookingRequest(BookingPreferences):
    """Confirmed v2 payload. Use from_draft for creation and validate_against for persisted data."""

    schema_version: int = Field(ge=2, le=2)
    service: Key
    frequency: Key
    assessment: BookingAssessment
    configuration: BookingRuleReferences

    @field_validator("assessment")
    @classmethod
    def require_bathrooms(cls, assessment: BookingAssessment) -> BookingAssessment:
        if not assessment.bathrooms:
            raise ValueError("At least one bathroom is required")
        return assessment

    @property
    def bathroom_count(self) -> int:
        return len(self.assessment.bathrooms)

    @classmethod
    def from_draft(cls, draft: BookingDraft, configuration: "BookingConfiguration") -> Self:
        checked = draft.validate_against(configuration.rules, complete=True)
        data = checked.model_dump(mode="json", exclude={"bathroom_count"})
        return cls.model_validate(data | {"schema_version": 2, "configuration": configuration.item_ids})

    def validate_against(self, configuration: "BookingConfiguration") -> AssessmentResult:
        if self.configuration.model_dump() != configuration.item_ids:
            raise ValueError("Booking configuration does not match the confirmed revisions")
        draft = BookingDraft(service=self.service, frequency=self.frequency, assessment=self.assessment)
        result = draft.assess(configuration.rules, complete=True)
        if result is None or result.assessment != self.assessment:
            raise ValueError("Confirmed assessment contains inapplicable answers")
        return result


BOOKING_REQUEST = TypeAdapter(BookingRequest | LegacyBookingRequest)
