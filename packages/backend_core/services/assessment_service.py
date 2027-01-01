"""Assess a booking and its individual bathrooms against one configured profile."""

from backend_core.schemas.assessment import (
    AssessmentQuestion, AssessmentResult, BathroomAssessment, BookingAssessment, ReviewReason,
)
from backend_core.schemas.assessment_rules import AssessmentRules, ScopeAssessment
from backend_core.schemas.rules import MISSING


class AssessmentService:
    def __init__(self, rules: AssessmentRules, profile: str):
        self._factors = rules.factors_for(profile)

    def evaluate(self, assessment: BookingAssessment, *, bathroom_count: int | None = None) -> AssessmentResult:
        """Report incomplete information without guessing answers or creating rooms."""
        supplied = len(assessment.bathrooms)
        if bathroom_count is None:
            bathroom_count = max(1, supplied)
        if type(bathroom_count) is not int or bathroom_count < 1 or supplied > bathroom_count:
            raise ValueError("Invalid requested bathroom count")

        booking = ScopeAssessment.evaluate(self._factors, assessment.booking)
        result = AssessmentResult(
            assessment=BookingAssessment(booking=booking.answers),
            inapplicable_booking=booking.inapplicable, inapplicable_bathrooms=[],
            applicable_questions=[], missing_bathrooms=bathroom_count - supplied, review_reasons=[],
        )
        self._collect(result, booking)
        for index, room in enumerate(assessment.bathrooms):
            checked = ScopeAssessment.evaluate(self._factors, room.answers, booking=booking)
            result.assessment.bathrooms.append(BathroomAssessment(label=room.label, answers=checked.answers))
            result.inapplicable_bathrooms.append(checked.inapplicable)
            self._collect(result, checked, index)
        if result.missing_bathrooms:
            # Ask about the next room without creating empty rooms from a supplied count.
            next_room = ScopeAssessment.evaluate(self._factors, {}, booking=booking)
            self._collect(result, next_room, supplied)
        return result

    def _collect(self, result: AssessmentResult, scope: ScopeAssessment, index: int | MISSING = MISSING) -> None:
        for key in scope.applicable:
            factor = self._factors[key]
            result.applicable_questions.append(AssessmentQuestion(
                factor=key, bathroom_index=index, question=factor.question, type=factor.type,
                options=factor.options, required=factor.required, answered=key in scope.answers,
            ))
        for key in scope.review_factors:
            result.review_reasons.append(ReviewReason(factor=key, bathroom_index=index, value=scope.answers[key]))
