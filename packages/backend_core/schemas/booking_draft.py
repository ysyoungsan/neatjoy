"""Partial booking edits and the progress returned to the conversation."""

from typing import Annotated, Literal, Self

from pydantic import ConfigDict, Field, model_validator

from .assessment import AssessmentQuestion, BathroomAssessment, BathroomIndex
from .booking import BookingDraft
from .rules import MISSING, RuleValue
from .workflow import Contract, Key


BookingRevision = Annotated[int, Field(ge=0)]
ChangeOperation = Literal["set", "clear"]
ChangeScope = Literal["draft", "booking", "bathroom"]


class BookingDraftChange(Contract):
    """An omitted key targets the indexed bathroom itself instead of one answer."""

    model_config = ConfigDict(allow_inf_nan=False)

    operation: ChangeOperation
    scope: ChangeScope
    key: Key | MISSING = MISSING
    bathroom_index: BathroomIndex | MISSING = MISSING
    value: RuleValue | BathroomAssessment | MISSING = MISSING

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        if (self.operation == "set") != (self.value is not MISSING):
            raise ValueError("Only set requires a value")
        if (self.scope == "bathroom") != (self.bathroom_index is not MISSING):
            raise ValueError("Only bathroom changes require a bathroom index")
        if self.scope != "bathroom" and self.key is MISSING:
            raise ValueError("A field or answer key is required")
        if self.scope == "draft" and (self.key == "assessment" or self.key not in BookingDraft.model_fields):
            raise ValueError("Unknown or protected draft field")
        if self.operation == "set" and (self.key is MISSING) != isinstance(self.value, BathroomAssessment):
            raise ValueError("Only a whole bathroom accepts a bathroom object")
        return self


class BookingDraftUpdate(Contract):
    booking_revision: BookingRevision
    changes: list[BookingDraftChange] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_targets(self) -> Self:
        targets = {}
        for change in self.changes:
            keys = targets.setdefault((change.scope, change.bathroom_index), set())
            if change.key in keys:
                raise ValueError("Duplicate booking change")
            if keys and (change.key is MISSING or MISSING in keys):
                raise ValueError("Cannot edit individual answers and the whole bathroom together")
            keys.add(change.key)
        return self


class BookingProgress(Contract):
    """Derived from the current draft and active rules. Only the draft is stored."""

    booking_revision: BookingRevision
    draft: BookingDraft
    missing_fields: list[Key]
    missing_bathrooms: int = Field(ge=0)
    questions: list[AssessmentQuestion]
    assessment_complete: bool
    draft_complete: bool
    ready_for_confirmation: bool
