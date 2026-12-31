"""Booking-level assessment and per-bathroom questions shared by Flask and the Worker."""

import pytest

from backend_core.schemas.assessment import AssessmentResult, BookingAssessment
from backend_core.schemas.assessment_rules import AssessmentRules
from backend_core.schemas.booking import BookingDraft, BookingRequest
from backend_core.schemas.rules import MISSING
from backend_core.services.assessment_service import AssessmentService

from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_booking_draft import configuration, draft_data
from .test_pricing_rules import pricing_data
from .test_service_rules import catalogue


@pytest.fixture
def evaluator(assessment_data):
    return AssessmentService(AssessmentRules.model_validate(assessment_data), "bathroom_assessment")


def test_missing_questions_are_ordered_and_scoped_to_the_right_bathroom(evaluator):
    assessment = BookingAssessment(bathrooms=[{"answers": {"screen": True}}, {"answers": {}}])
    result = evaluator.evaluate(assessment)
    assert not result.complete
    assert not result.requires_review
    assert result.missing_bathrooms == 0
    assert [(q.factor, q.bathroom_index) for q in result.missing_required] == [
        ("access", MISSING), ("buildup", 0), ("screen", 1),
    ]
    assert [q.factor for q in result.applicable_questions] == ["access", "screen", "buildup", "screen"]
    assert result.unanswered_questions == result.missing_required
    assert result.inapplicable_bathrooms == [set(), set()]
    question = result.missing_required[1]
    assert question.model_dump(mode="json") == {
        "factor": "buildup", "bathroom_index": 0, "question": "How much buildup is on the screen?",
        "type": "choice", "options": ["light", "heavy", "unsure"], "required": True, "answered": False,
    }


def test_complete_assessment_collects_every_review_reason_once(evaluator):
    assessment = BookingAssessment(booking={"access": True}, bathrooms=[
        {"label": "Main", "answers": {"screen": True, "buildup": "heavy"}},
        {"label": "Ensuite", "answers": {"screen": True, "buildup": "unsure", "details": "Check glass"}},
        {"answers": {"screen": False}},
    ])
    result = evaluator.evaluate(assessment)
    assert result.complete and result.requires_review
    assert result.assessment == assessment
    assert not result.missing_required
    optional, = result.unanswered_questions
    assert optional.factor == "details" and optional.bathroom_index == 0 and not optional.required
    assert result.model_dump(mode="json")["review_reasons"] == [
        {"factor": "access", "value": True},
        {"factor": "buildup", "bathroom_index": 0, "value": "heavy"},
        {"factor": "buildup", "bathroom_index": 1, "value": "unsure"},
    ]
    assert AssessmentResult.model_validate_json(result.model_dump_json()) == result


def test_corrections_drop_obsolete_questions_answers_and_review_reasons(evaluator):
    answers = {"screen": True, "buildup": "heavy", "details": "Staining"}
    assessment = BookingAssessment(booking={"access": False}, bathrooms=[{"answers": answers}])
    assert evaluator.evaluate(assessment).requires_review
    assessment.bathrooms[0].answers["screen"] = False
    result = evaluator.evaluate(assessment)
    assert result.complete and not result.requires_review
    assert result.assessment.bathrooms[0].answers == {"screen": False}
    assert result.inapplicable_bathrooms == [{"buildup", "details"}]
    assert [q.factor for q in result.applicable_questions] == ["access", "screen"]
    assert not result.unanswered_questions
    assert assessment.bathrooms[0].answers["buildup"] == "heavy"


def test_booking_answers_control_follow_ups_without_sharing_room_answers(assessment_data):
    assessment_data["factors"][-1].update(
        when={"factor": "access", "operator": "equals", "value": True}, required=True,
    )
    service = AssessmentService(AssessmentRules.model_validate(assessment_data), "bathroom_assessment")
    assessment = BookingAssessment(bathrooms=[
        {"answers": {"screen": False, "details": "Side door"}}, {"answers": {"screen": False}},
    ])
    unknown = service.evaluate(assessment)
    assert [q.factor for q in unknown.missing_required] == ["access"]
    assert "details" not in unknown.assessment.bathrooms[0].answers
    assessment.booking["access"] = True
    result = service.evaluate(assessment)
    assert not result.complete and result.requires_review
    assert [(q.factor, q.bathroom_index) for q in result.missing_required] == [("details", 1)]
    assert len(result.review_reasons) == 1


def test_exclusions_propagate_from_booking_to_room_only_when_confirmed(assessment_data):
    assessment_data["factors"][1]["when"] = {"factor": "access", "operator": "equals", "value": True}
    assessment_data["profiles"] = assessment_data["profiles"][:1]
    service = AssessmentService(AssessmentRules.model_validate(assessment_data), "bathroom_assessment")
    assessment = BookingAssessment(bathrooms=[{"answers": {}}])
    assert service.evaluate(assessment).inapplicable_bathrooms == [set()]
    assessment.booking["access"] = False
    assert service.evaluate(assessment).inapplicable_bathrooms == [{"screen", "buildup", "details"}]


def test_multi_choice_returns_one_reason_per_factor_and_keeps_empty_selections(assessment_data):
    assessment_data["factors"][0].update(
        type="multi_choice", options=["gate", "stairs", "lift"], review_on=["gate", "stairs"],
    )
    service = AssessmentService(AssessmentRules.model_validate(assessment_data), "bathroom_assessment")
    assessment = BookingAssessment(booking={"access": ["gate", "stairs"]}, bathrooms=[{"answers": {"screen": False}}])
    result = service.evaluate(assessment)
    reason, = result.review_reasons
    assert reason.value == ["gate", "stairs"]
    assessment.booking["access"] = []
    updated = service.evaluate(assessment)
    assert updated.complete and not updated.requires_review
    assert updated.assessment.booking == {"access": []}
    assert reason.value == ["gate", "stairs"]


@pytest.mark.parametrize("count", [True, 0, -1, 1.0, "2", 1])
def test_invalid_or_contradictory_counts_are_rejected(evaluator, count):
    assessment = BookingAssessment(bathrooms=[{"answers": {}}, {"answers": {}}])
    with pytest.raises(ValueError, match="count"):
        evaluator.evaluate(assessment, bathroom_count=count)


def test_incomplete_draft_does_not_invent_bathrooms_or_answers(configuration):
    rules = configuration.rules
    assert BookingDraft().assess(rules) is None
    draft = BookingDraft(service="bathroom_cleaning", bathroom_count=2)
    result = draft.assess(rules)
    assert not result.complete and result.missing_bathrooms == 2
    assert [(q.factor, q.bathroom_index) for q in result.missing_required] == [("access", MISSING), ("screen", 0)]
    assert result.assessment.bathrooms == []
    assert draft.assessment is MISSING
    draft.assessment = BookingAssessment(booking={"access": False}, bathrooms=[{"answers": {"screen": False}}])
    partial = draft.assess(rules)
    assert not partial.complete and partial.missing_bathrooms == 1
    assert [(q.factor, q.bathroom_index) for q in partial.missing_required] == [("screen", 1)]
    assert len(partial.assessment.bathrooms) == 1


def test_profile_with_only_bathroom_questions_can_start_before_first_room(assessment_data):
    service = AssessmentService(AssessmentRules.model_validate(assessment_data), "short_assessment")
    result = service.evaluate(BookingAssessment())
    assert not result.complete and not result.assessment.bathrooms
    initial, = result.unanswered_questions
    assert initial.factor == "screen" and initial.bathroom_index == 0


def test_same_assessment_for_draft_and_confirmed_request(configuration, draft_data):
    draft = BookingDraft.model_validate(draft_data)
    result = draft.assess(configuration.rules)
    request = BookingRequest.from_draft(draft, configuration)
    assert request.validate_against(configuration) == result
    assert result.complete and result.requires_review
    assert "review_reasons" not in request.model_dump(mode="json")
    assert "applicable_questions" not in request.model_dump(mode="json")


@pytest.mark.parametrize("invalid", [{"access": True}, {"other": True}, {"screen": 0}, {"buildup": "invented"}])
def test_service_rejects_wrong_scope_unknown_and_invalid_answers(evaluator, invalid):
    with pytest.raises(ValueError):
        evaluator.evaluate(BookingAssessment(bathrooms=[{"answers": invalid}]))
