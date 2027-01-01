"""Partial edits on the same draft and assessment contracts as confirmation."""

import pytest
from pydantic import ValidationError

from backend_core.schemas.booking import BookingDraft, BookingRequest
from backend_core.schemas.booking_draft import BookingDraftChange, BookingDraftUpdate
from backend_core.schemas.booking_rules import BookingRules
from backend_core.schemas.rules import MISSING
from backend_core.services.booking_draft_service import BookingDraftEditor

from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_booking_draft import configuration, draft_data
from .test_pricing_rules import pricing_data
from .test_service_rules import catalogue


@pytest.fixture
def editor(configuration):
    return BookingDraftEditor(configuration.rules)


@pytest.mark.parametrize("change", [
    {"operation": "set", "scope": "draft", "key": "service"},
    {"operation": "set", "scope": "draft", "key": "service", "value": None},
    {"operation": "clear", "scope": "draft", "key": "frequency", "value": "one_off"},
    {"operation": "clear", "scope": "bathroom", "key": "screen"},
    {"operation": "clear", "scope": "bathroom", "bathroom_index": -1},
    {"operation": "clear", "scope": "booking", "key": "access", "bathroom_index": 1},
    {"operation": "clear", "scope": "draft", "key": "assessment"},
    {"operation": "clear", "scope": "draft", "key": "selected_customer_property_id"},
    {"operation": "set", "scope": "draft", "key": "booking_revision", "value": 1},
    {"operation": "set", "scope": "draft", "key": "price", "value": 100},
    {"operation": "set", "scope": "draft", "key": "customer_id", "value": "injected"},
    {"operation": "set", "scope": "booking", "key": "access", "value": float("nan")},
])
def test_change_rejects_ambiguous_or_protected_fields(change):
    with pytest.raises(ValidationError):
        BookingDraftChange.model_validate(change)


def test_update_requires_a_revision_and_unambiguous_changes():
    answer = {"operation": "clear", "scope": "bathroom", "bathroom_index": 0, "key": "screen"}
    room = {"operation": "clear", "scope": "bathroom", "bathroom_index": 0}
    for revision in [-1, True, "0", None]:
        with pytest.raises(ValidationError):
            BookingDraftUpdate(booking_revision=revision, changes=[answer])
    for changes in [[], [answer, answer], [room, answer], [answer, room]]:
        with pytest.raises(ValidationError):
            BookingDraftUpdate(booking_revision=0, changes=changes)


def test_appended_bathrooms_allow_distinct_answers_per_index():
    room = {"operation": "set", "scope": "bathroom", "bathroom_index": 0,
            "value": {"label": "Main", "answers": {"screen": True}}}
    answer = {"operation": "set", "scope": "bathroom", "bathroom_index": 0,
              "key": "buildup", "value": "light"}
    second = room | {"bathroom_index": 1, "value": {"answers": {}}}
    BookingDraftUpdate(booking_revision=1, changes=[room, second, answer, answer | {"bathroom_index": 1}])

    duplicate = answer | {"key": "screen", "value": False}
    remove = {"operation": "clear", "scope": "bathroom", "bathroom_index": 0}
    for changes in ([room, duplicate], [room, room], [room, remove], [remove, answer], [answer, room]):
        with pytest.raises(ValidationError):
            BookingDraftUpdate(booking_revision=1, changes=changes)


def test_corrections_preserve_omitted_fields_and_prune_follow_ups(editor, configuration, draft_data):
    draft = BookingDraft.model_validate(draft_data)
    update = BookingDraftUpdate(booking_revision=4, changes=[
        {"operation": "set", "scope": "bathroom", "bathroom_index": 0, "key": "screen", "value": False},
        {"operation": "clear", "scope": "draft", "key": "access_notes"},
        {"operation": "set", "scope": "draft", "key": "preferred_time", "value": "afternoon"},
    ])
    result = editor.evaluate(draft, booking_revision=4, changes=update.changes)
    assert draft.model_dump(mode="json") == draft_data
    assert result.draft.preferred_time == "afternoon" and result.draft.access_notes is MISSING
    assert result.draft.preferred_date == draft.preferred_date
    first, second = result.draft.assessment.bathrooms
    assert first.label == "Main" and first.answers == {"screen": False}
    assert second == draft.assessment.bathrooms[1]
    assert result.questions == [] and result.assessment_complete and result.draft_complete
    assert not result.ready_for_confirmation
    assert BookingRequest.from_draft(result.draft, configuration).bathroom_count == 2


def test_progress_distinguishes_missing_frequency_from_incomplete_assessment(editor, draft_data):
    draft_data.pop("frequency")
    draft = BookingDraft.model_validate(draft_data)
    result = editor.evaluate(draft, booking_revision=0, location=("AU", "2000"))
    assert result.assessment_complete and not result.draft_complete and not result.ready_for_confirmation
    assert result.missing_fields == ["frequency"]
    cleared = editor.evaluate(draft, booking_revision=0, changes=[
        BookingDraftChange(operation="clear", scope="bathroom", bathroom_index=0, key="buildup"),
    ])
    assert not cleared.assessment_complete
    question, = cleared.questions
    assert question.bathroom_index == 0 and question.factor == "buildup" and question.required


def test_room_reduction_requires_an_explicit_index(editor, draft_data):
    draft = BookingDraft.model_validate(draft_data)
    count = BookingDraftChange(operation="set", scope="draft", key="bathroom_count", value=1)
    with pytest.raises(ValueError, match="More bathrooms"):
        editor.evaluate(draft, booking_revision=0, changes=[count])
    result = editor.evaluate(draft, booking_revision=0, changes=[
        count, BookingDraftChange(operation="clear", scope="bathroom", bathroom_index=0),
        BookingDraftChange(operation="set", scope="bathroom", bathroom_index=1, key="screen", value=True),
    ])
    assert result.draft.assessment.bathrooms[0].answers == {"screen": True}
    assert [(q.factor, q.bathroom_index) for q in result.questions] == [("buildup", 0)]
    assert draft.model_dump(mode="json") == draft_data


def test_service_change_uses_new_profile_and_keeps_compatible_answers(booking_configuration, draft_data):
    services = booking_configuration["service_rules"]["services"]
    services.append(services[0] | {"key": "alternative", "assessment_profile": "short_assessment"})
    draft = BookingDraft.model_validate(draft_data)
    editor = BookingDraftEditor(BookingRules.model_validate(booking_configuration))
    result = editor.evaluate(draft, booking_revision=0, changes=[
        BookingDraftChange(operation="set", scope="draft", key="service", value="alternative"),
    ])
    assert result.draft.assessment.booking == {}
    assert result.draft.assessment.bathrooms == draft.assessment.bathrooms
    assert result.draft_complete


def test_append_a_named_bathroom_and_clear_service_without_losing_room_details(editor):
    update = BookingDraftUpdate(booking_revision=0, changes=[
        {"operation": "set", "scope": "bathroom", "bathroom_index": 0,
         "value": {"label": "Ensuite", "answers": {"screen": True}}},
        {"operation": "set", "scope": "draft", "key": "bathroom_count", "value": 2},
        {"operation": "set", "scope": "draft", "key": "service", "value": "bathroom_cleaning"},
    ])
    progress = editor.evaluate(BookingDraft(), booking_revision=0, changes=update.changes)
    assert progress.missing_bathrooms == 1
    assert progress.draft.assessment.bathrooms[0].label == "Ensuite"
    cleared = editor.evaluate(progress.draft, booking_revision=1, changes=[
        BookingDraftChange(operation="clear", scope="draft", key="service"),
    ])
    assert cleared.draft.assessment == progress.draft.assessment
    assert not cleared.assessment_complete and not cleared.questions
    assert cleared.missing_bathrooms == 1 and "service" in cleared.missing_fields


def test_answer_requires_a_service_and_an_existing_question_to_clear(editor):
    with pytest.raises(ValueError, match="service"):
        editor.evaluate(BookingDraft(), booking_revision=0, changes=[
            BookingDraftChange(operation="set", scope="booking", key="access", value=False),
        ])
    with pytest.raises(ValueError, match="clear"):
        editor.evaluate(BookingDraft(service="bathroom_cleaning"), booking_revision=0, changes=[
            BookingDraftChange(operation="clear", scope="booking", key="unknown"),
        ])


@pytest.mark.parametrize("change", [
    {"scope": "draft", "key": "frequency", "value": "unavailable"},
    {"scope": "draft", "key": "preferred_date", "value": "2027-02-29"},
    {"scope": "draft", "key": "bathroom_count", "value": True},
    {"scope": "booking", "key": "screen", "value": True},
    {"scope": "bathroom", "bathroom_index": 0, "key": "unknown", "value": 3},
    {"scope": "bathroom", "bathroom_index": 0, "key": "buildup", "value": "heavy"},
    {"scope": "bathroom", "bathroom_index": 1, "key": "screen", "value": False},
])
def test_invalid_explicit_changes_fail_the_batch(editor, change):
    with pytest.raises(ValueError):
        editor.evaluate(BookingDraft(), booking_revision=0, changes=[
            BookingDraftChange(operation="set", scope="draft", key="service", value="bathroom_cleaning"),
            BookingDraftChange(operation="set", **change),
        ])
