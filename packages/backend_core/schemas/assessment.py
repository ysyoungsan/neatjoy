"""Booking assessment inputs, applicable questions and internal review reasons."""

from typing import Annotated

from pydantic import ConfigDict, Field

from .rules import DisplayText, FactorType, MISSING, RuleValue
from .workflow import Contract, Key


BathroomIndex = Annotated[int, Field(ge=0)]


class BathroomAssessment(Contract):
    model_config = ConfigDict(allow_inf_nan=False)

    label: DisplayText | MISSING = MISSING
    answers: dict[Key, RuleValue]


class BookingAssessment(Contract):
    model_config = ConfigDict(allow_inf_nan=False)

    booking: dict[Key, RuleValue] = Field(default_factory=dict)
    bathrooms: list[BathroomAssessment] = Field(default_factory=list)


class AssessmentQuestion(Contract):
    """Question details safe to share without exposing internal review criteria."""

    factor: Key
    bathroom_index: BathroomIndex | MISSING = MISSING
    question: DisplayText
    type: FactorType
    options: list[Key] | MISSING = MISSING
    required: bool
    answered: bool


class ReviewReason(Contract):
    factor: Key
    bathroom_index: BathroomIndex | MISSING = MISSING
    value: RuleValue


class AssessmentResult(Contract):
    assessment: BookingAssessment
    applicable_questions: list[AssessmentQuestion]
    inapplicable_booking: set[Key]
    inapplicable_bathrooms: list[set[Key]]
    missing_bathrooms: int = Field(ge=0)
    review_reasons: list[ReviewReason]

    @property
    def unanswered_questions(self) -> list[AssessmentQuestion]:
        return [question for question in self.applicable_questions if not question.answered]

    @property
    def missing_required(self) -> list[AssessmentQuestion]:
        return [question for question in self.unanswered_questions if question.required]

    @property
    def complete(self) -> bool:
        return self.missing_bathrooms == 0 and not self.missing_required

    @property
    def requires_review(self) -> bool:
        return bool(self.review_reasons)
