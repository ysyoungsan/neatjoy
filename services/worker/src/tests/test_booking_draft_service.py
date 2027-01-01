"""Owner-scoped draft edits using the active booking rules on disposable PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from backend_core.db.models import Conversation
from backend_core.repositories.conversation import BookingRevisionConflict, ConversationRepository
from backend_core.schemas.booking_draft import BookingDraftChange, BookingDraftUpdate
from backend_core.schemas.conversation import JoyReply
from backend_core.services.booking_draft_service import BookingDraftService
from backend_core.services.conversation_service import ConversationService

from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_booking_workflow import _publish
from .test_conversation_repositories import _customer, _guest, _saved_property, owner
from .test_input_registration import _customer_property
from .test_pricing_rules import pricing_data
from .test_service_rules import catalogue


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1", reason="Requires disposable PostgreSQL",
)


def _set_field(key, value):
    return BookingDraftChange(operation="set", scope="draft", key=key, value=value)


def _edit(revision, key, value):
    return BookingDraftUpdate(booking_revision=revision, changes=[_set_field(key, value)])


def _complete_update(revision):
    return BookingDraftUpdate(booking_revision=revision, changes=[
        _set_field("frequency", "one_off"),
        _set_field("service", "bathroom_cleaning"),
        {"operation": "set", "scope": "booking", "key": "access", "value": True},
        {"operation": "set", "scope": "bathroom", "bathroom_index": 0, "key": "screen", "value": False},
    ])


def test_review_action_matches_committed_edits_and_replays_after_a_switch(sessions, booking_configuration):
    customer_id = _customer(sessions)
    service = ConversationService(sessions)
    chat = service.create_conversation(customer_id=customer_id)
    with sessions() as session, session.begin():
        _publish(session, booking_configuration)
        first = _saved_property(session, customer_id).id
        second = _saved_property(session, customer_id, "2 Test St").id

    request = dict(text="Review my request", client_message_key="review", customer_id=customer_id)
    message = service.start_turn(chat.id, **request).customer_message
    reply = JoyReply(text="Review the details", action="review_booking")
    with pytest.raises(BookingRevisionConflict):
        service.save_assistant_reply(
            chat.id, message.id, customer_id=customer_id, reply=reply,
            booking_update=_complete_update(0), expected_booking_revision=0,
        )
    # A complete draft without a selection cannot be offered for review. Edits roll back too.
    retry = service.start_turn(chat.id, **request)
    assert retry.booking_revision == 0 and retry.booking_draft is None
    service.select_property(chat.id, customer_id=customer_id, customer_property_id=first, booking_revision=0)
    with pytest.raises(BookingRevisionConflict):
        service.save_assistant_reply(
            chat.id, message.id, customer_id=customer_id, reply=reply, expected_booking_revision=1,
        )

    save = partial(
        service.save_assistant_reply, chat.id, message.id, customer_id=customer_id, reply=reply,
        booking_update=_complete_update(1), expected_booking_revision=1,
    )
    saved = save()
    assert saved.assistant_message.content_json == {
        "blocks": [{"type": "text", "text": reply.text}], "action": "review_booking", "booking_revision": 2,
    }
    service.select_property(chat.id, customer_id=customer_id, customer_property_id=second, booking_revision=2)
    assert save() == service.start_turn(chat.id, **request) == saved
    assert service.get_history(chat.id, customer_id=customer_id).messages == [message, saved.assistant_message]
    assert service.list_properties(chat.id, customer_id=customer_id).booking_revision == 3


def test_booking_tools_use_the_current_owners_location_and_reject_a_stale_estimate(sessions, booking_configuration):
    customer_id = _customer(sessions)
    service = ConversationService(sessions)
    chat = service.create_conversation(customer_id=customer_id)
    with sessions() as session, session.begin():
        published = _publish(session, booking_configuration)
        first = _saved_property(session, customer_id).id
        second = _saved_property(session, customer_id, "2 Test St", postcode="2001").id
    with pytest.raises(PermissionError):
        service.get_booking_context(chat.id, booking_revision=0, customer_id=_customer(sessions))
    assert service.get_booking_context(chat.id, customer_id=customer_id, booking_revision=0).location is None
    service.select_property(chat.id, customer_id=customer_id, customer_property_id=first, booking_revision=0)
    request = dict(customer_id=customer_id, text="How much?", client_message_key="price")
    pending = service.start_turn(chat.id, **request)
    context = service.get_booking_context(chat.id, customer_id=customer_id, booking_revision=pending.booking_revision)
    assert context.configuration == published and context.location == ("AU", "2000")

    service.select_property(chat.id, customer_id=customer_id, customer_property_id=second, booking_revision=1)
    with pytest.raises(BookingRevisionConflict):
        service.get_booking_context(chat.id, customer_id=customer_id, booking_revision=1)
    with pytest.raises(BookingRevisionConflict):
        service.save_assistant_reply(
            chat.id, pending.customer_message.id, customer_id=customer_id, expected_booking_revision=1,
            reply=JoyReply(text="Estimate for previous address", action="none"),
        )
    retry = service.start_turn(chat.id, **request)
    assert retry.history == [pending.customer_message] and retry.booking_revision == 2
    assert service.get_booking_context(chat.id, customer_id=customer_id, booking_revision=2).location == ("AU", "2001")


def test_turn_saves_one_batch_and_replays_without_restoring_discarded_data(sessions, booking_configuration, owner):
    with sessions() as session, session.begin():
        _publish(session, booking_configuration)
    service = ConversationService(sessions)
    chat = service.create_conversation(**owner)
    request = dict(text="Two bathrooms", client_message_key="first", **owner)
    interrupted = service.start_turn(chat.id, **request)
    interrupted.stage_booking_changes([_set_field("bathroom_count", 1)])

    # A timeout after a tool call leaves only the original customer message.
    pending = service.start_turn(chat.id, **request)
    assert pending.history == [interrupted.customer_message]
    assert pending.booking_draft is pending.booking_update is None
    assert pending.booking_revision == 0
    pending.stage_booking_changes([_set_field("bathroom_count", 2)])
    pending.stage_booking_changes([_set_field("access_notes", "Private note")])
    reply = JoyReply(text="Two bathrooms recorded", action="none")
    saved = service.save_assistant_reply(
        chat.id, pending.customer_message.id, reply=reply, booking_update=pending.booking_update, **owner,
    )
    assert service.start_turn(chat.id, **request) == saved
    follow_up = dict(text="Thanks", client_message_key="second", history_limit=1, **owner)
    current = service.start_turn(chat.id, **follow_up)
    assert current.booking_revision == 1
    assert current.booking_draft.model_dump() == {"bathroom_count": 2, "access_notes": "Private note"}
    assert set(current.model_dump()) == {"history"}
    assert "Private note" not in service.get_history(chat.id, **owner).model_dump_json()

    with sessions() as session, session.begin():
        ConversationRepository(session, **owner).discard_booking(chat.id, expected_revision=1)
    assert service.save_assistant_reply(
        chat.id, pending.customer_message.id, reply=reply, booking_update=interrupted.booking_update, **owner,
    ) == saved
    retry = service.start_turn(chat.id, **follow_up)
    assert retry.booking_revision == 2 and retry.booking_draft is None


def test_failed_or_stale_draft_rolls_back_reply_and_retry_reloads_latest(sessions, booking_configuration, owner):
    service = ConversationService(sessions)
    chat = service.create_conversation(**owner)
    request = dict(text="Morning please", client_message_key="first", **owner)
    pending = service.start_turn(chat.id, **request)
    question = pending.customer_message
    reply = JoyReply(text="Morning recorded", action="none")
    change = _edit(0, "preferred_time", "morning")
    with pytest.raises(LookupError):
        service.save_assistant_reply(chat.id, question.id, reply=reply, booking_update=change, **owner)
    with sessions() as session, session.begin():
        _publish(session, booking_configuration)
    with pytest.raises(ValueError, match="Unsupported service"):
        service.save_assistant_reply(
            chat.id, question.id, reply=reply, booking_update=_edit(0, "service", "unknown"), **owner,
        )
    assert service.start_turn(chat.id, **request) == pending

    with sessions() as session, session.begin():
        BookingDraftService(session, **owner).update(chat.id, _edit(0, "bathroom_count", 2))
    with pytest.raises(BookingRevisionConflict):
        service.save_assistant_reply(chat.id, question.id, reply=reply, booking_update=change, **owner)
    retry = service.start_turn(chat.id, **request)
    assert retry.history == [question]
    assert retry.booking_revision == 1 and retry.booking_draft.bathroom_count == 2
    retry.stage_booking_changes(change.changes)
    service.save_assistant_reply(chat.id, question.id, reply=reply, booking_update=retry.booking_update, **owner)
    with sessions() as session:
        row = session.get(Conversation, chat.id)
        assert row.booking_revision == 2
        assert row.booking_draft == {"bathroom_count": 2, "preferred_time": "morning"}


def test_concurrent_message_retries_save_only_the_winning_replies_edits(fresh_postgres_engine, booking_configuration):
    sessions = partial(Session, fresh_postgres_engine)
    with sessions() as session, session.begin():
        _publish(session, booking_configuration)
    service = ConversationService(sessions)
    owner = {"customer_id": _customer(sessions)}
    chat = service.create_conversation(**owner)
    ready = Barrier(2, timeout=10)

    def retry(count):
        pending = service.start_turn(chat.id, text="Bathrooms", client_message_key="first", **owner)
        pending.stage_booking_changes([_set_field("bathroom_count", count)])
        ready.wait()
        return service.save_assistant_reply(
            chat.id, pending.customer_message.id, reply=JoyReply(text=str(count), action="select_property"),
            booking_update=pending.booking_update, expected_booking_revision=pending.booking_revision, **owner,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(retry, [1, 2])
    assert first == second
    assert first.assistant_message.content_json["booking_revision"] == 1
    assert service.get_history(chat.id, **owner).messages == [first.customer_message, first.assistant_message]
    count = int(first.assistant_message.content_json["blocks"][0]["text"])
    with sessions() as session:
        row = session.get(Conversation, chat.id)
        assert row.booking_revision == 1
        assert row.booking_draft == {"bathroom_count": count}


def test_partial_edits_are_atomic_and_revision_checked(db_session, booking_configuration, owner):
    service = BookingDraftService(db_session, **owner)
    conversations = ConversationRepository(db_session, **owner)
    with db_session.begin():
        _publish(db_session, booking_configuration)
        chat = conversations.create()
        assert service.get_progress(chat.id).booking_revision == 0
        initial = service.update(chat.id, _edit(0, "bathroom_count", 2))
        assert initial.booking_revision == 1
        assert service.update(chat.id, _edit(1, "bathroom_count", 2)) == initial
        with pytest.raises(BookingRevisionConflict):
            service.update(chat.id, _edit(0, "bathroom_count", 1))

        invalid = BookingDraftUpdate(booking_revision=1, changes=[
            {"operation": "set", "scope": "draft", "key": "service", "value": "bathroom_cleaning"},
            {"operation": "set", "scope": "bathroom", "bathroom_index": 0, "key": "screen", "value": 1},
        ])
        with pytest.raises(ValueError):
            service.update(chat.id, invalid)
        assert service.get_progress(chat.id) == initial
        saved = service.update(chat.id, _edit(1, "service", "bathroom_cleaning"))
        assert saved.booking_revision == 2
        assert saved.missing_bathrooms == 2
        assert not saved.ready_for_confirmation
        assert chat.booking_draft == {"bathroom_count": 2, "service": "bathroom_cleaning"}
        assert service.get_progress(chat.id) == saved

        with pytest.raises(BookingRevisionConflict):
            conversations.discard_booking(chat.id, expected_revision=1)
        assert conversations.discard_booking(chat.id, expected_revision=2) == 3
        assert conversations.discard_booking(chat.id, expected_revision=3) == 3
        assert chat.booking_draft is None


def test_draft_requires_current_owner_open_conversation_and_active_rules(db_session, sessions, booking_configuration):
    guest = _guest(sessions)
    owner = {"guest_session_id": guest.guest_session_id}
    service = BookingDraftService(db_session, **owner)
    stranger = BookingDraftService(db_session, customer_id=_customer(sessions))
    with db_session.begin():
        conversations = ConversationRepository(db_session, **owner)
        chat = conversations.create()
        change = _edit(0, "service", "bathroom_cleaning")
        with pytest.raises(LookupError):
            service.update(chat.id, change)
        assert chat.booking_revision == 0 and chat.booking_draft is None
        _publish(db_session, booking_configuration)
        with pytest.raises(PermissionError):
            stranger.get_progress(chat.id)
        with pytest.raises(PermissionError):
            stranger.update(chat.id, change)
        conversations.close(chat.id)
        with pytest.raises(ValueError, match="closed"):
            service.update(chat.id, change)


def test_rule_publication_changes_progress_without_rewriting_the_draft(db_session, booking_configuration, owner):
    with db_session.begin():
        _publish(db_session, booking_configuration)
        chat = ConversationRepository(db_session, **owner).create()
        service = BookingDraftService(db_session, **owner)
        original = service.update(chat.id, _edit(0, "service", "bathroom_cleaning"))
        assert [q.factor for q in original.questions] == ["access", "screen"]
        booking_configuration["service_rules"]["services"][0]["assessment_profile"] = "short_assessment"
        _publish(db_session, booking_configuration, version=2)
        refreshed = service.get_progress(chat.id)
        assert [q.factor for q in refreshed.questions] == ["screen"]
        assert refreshed.booking_revision == 1
        assert refreshed.draft == original.draft


def test_caller_rollback_and_clearing_last_field(db_session, booking_configuration, owner):
    with db_session.begin():
        _publish(db_session, booking_configuration)
        chat = ConversationRepository(db_session, **owner).create()
        service = BookingDraftService(db_session, **owner)
        service.update(chat.id, _edit(0, "bathroom_count", 1))
        with pytest.raises(RuntimeError), db_session.begin_nested():
            service.update(chat.id, _edit(1, "bathroom_count", 3))
            raise RuntimeError("Caller rolled back the turn")
        assert service.get_progress(chat.id).draft.bathroom_count == 1
        empty = service.update(chat.id, BookingDraftUpdate(booking_revision=1, changes=[
            {"operation": "clear", "scope": "draft", "key": "bathroom_count"},
        ]))
        assert empty.booking_revision == 2 and chat.booking_draft is None


@pytest.mark.parametrize("postcodes,ready", [(["2000"], True), ([], True), (["2001"], False)])
def test_only_an_eligible_selected_property_enables_confirmation(
    db_session, booking_configuration, postcodes, ready,
):
    booking_configuration["service_rules"]["service_area"]["postcodes"] = postcodes
    with db_session.begin():
        _publish(db_session, booking_configuration)
        link = _customer_property(db_session, uuid4().hex)
        conversations = ConversationRepository(db_session, customer_id=link.customer_id)
        chat = conversations.create()
        service = BookingDraftService(db_session, customer_id=link.customer_id)
        result = service.update(chat.id, _complete_update(0))
        assert result.booking_revision == 1 and result.draft_complete
        assert not result.ready_for_confirmation
        selected = service.select_property(chat.id, customer_property_id=link.id, expected_revision=1)
        assert selected.selected_customer_property_id == link.id and selected.booking_revision == 2
        progress = service.get_progress(chat.id)
        assert progress.draft == result.draft
        assert progress.ready_for_confirmation is ready
        assert "review_reasons" not in progress.model_dump_json()
        assert conversations.discard_booking(chat.id, expected_revision=2) == 3
        assert chat.selected_customer_property_id is None


def test_switch_keeps_preferences_and_rejects_edits_from_the_old_property(sessions, booking_configuration):
    customer_id = _customer(sessions)
    service = ConversationService(sessions)
    chat = service.create_conversation(customer_id=customer_id)
    preferences = {
        "service": "bathroom_cleaning", "frequency": "one_off",
        "preferred_date": "2027-03-05", "preferred_time": "morning",
    }
    fields = preferences | {"bathroom_count": 1, "access_notes": "Only for the first address"}
    with sessions() as session, session.begin():
        _publish(session, booking_configuration)
        first = _saved_property(session, customer_id).id
        second = _saved_property(session, customer_id, "2 Test St").id
        drafts = BookingDraftService(session, customer_id=customer_id)
        update = BookingDraftUpdate(booking_revision=0, changes=[
            *(_set_field(key, value) for key, value in fields.items()),
            {"operation": "set", "scope": "booking", "key": "access", "value": True},
            {"operation": "set", "scope": "bathroom", "bathroom_index": 0, "key": "screen", "value": False},
        ])
        initial = drafts.update(chat.id, update)
        assert initial.booking_revision == 1 and initial.draft_complete

    def select(link, revision):
        return service.select_property(
            chat.id, customer_id=customer_id, customer_property_id=link, booking_revision=revision,
        )

    assert select(first, 1).booking_revision == 2
    question = dict(text="Afternoon", client_message_key="time", customer_id=customer_id)
    pending = service.start_turn(chat.id, **question)
    assert pending.selected_customer_property_id == first and pending.booking_draft == initial.draft
    assert str(first) not in pending.model_dump_json()
    pending.stage_booking_changes([_set_field("preferred_time", "afternoon")])

    switched = select(second, 2)
    assert switched.booking_revision == 3 and switched.selected_customer_property_id == second
    assert select(second, 3) == switched
    with pytest.raises(BookingRevisionConflict):
        select(first, 2)
    with pytest.raises(BookingRevisionConflict):
        service.save_assistant_reply(
            chat.id, pending.customer_message.id, reply=JoyReply(text="Updated", action="none"),
            booking_update=pending.booking_update, customer_id=customer_id,
        )
    retry = service.start_turn(chat.id, **question)
    assert retry.history == [pending.customer_message]
    assert retry.selected_customer_property_id == second and retry.booking_revision == 3
    assert retry.booking_draft.model_dump(mode="json") == preferences
    with sessions() as session, session.begin():
        drafts = BookingDraftService(session, customer_id=customer_id)
        assert not drafts.get_progress(chat.id).ready_for_confirmation
        assert drafts.update(chat.id, _edit(3, "bathroom_count", 2)).booking_revision == 4
    assert select(second, 4).booking_revision == 4
    assert service.start_turn(chat.id, **question).booking_draft.bathroom_count == 2


def test_switch_clears_the_draft_when_only_address_details_remain(db_session, sessions, booking_configuration):
    customer_id = _customer(sessions)
    with db_session.begin():
        _publish(db_session, booking_configuration)
        first = _saved_property(db_session, customer_id)
        second = _saved_property(db_session, customer_id, "2 Test St")
        chat = ConversationRepository(db_session, customer_id=customer_id).create()
        drafts = BookingDraftService(db_session, customer_id=customer_id)
        drafts.select_property(chat.id, customer_property_id=first.id, expected_revision=0)
        drafts.update(chat.id, _edit(1, "access_notes", "Only for the first address"))
        drafts.select_property(chat.id, customer_property_id=second.id, expected_revision=2)
        db_session.refresh(chat)
        assert chat.booking_draft is None and chat.booking_revision == 3
        assert chat.selected_customer_property_id == second.id


def test_property_selection_requires_a_customer_and_revision_and_rolls_back(db_session, sessions):
    guest_id = _guest(sessions).guest_session_id
    customer_id = _customer(sessions)
    with db_session.begin():
        link = _saved_property(db_session, customer_id)
        guest_chat = ConversationRepository(db_session, guest_session_id=guest_id).create()
        guest = BookingDraftService(db_session, guest_session_id=guest_id)
        with pytest.raises(PermissionError):
            guest.select_property(guest_chat.id, customer_property_id=link.id, expected_revision=0)
        chat = ConversationRepository(db_session, customer_id=customer_id).create()
        drafts = BookingDraftService(db_session, customer_id=customer_id)
        for revision in [None, -1, True, "0"]:
            with pytest.raises(ValueError):
                drafts.select_property(chat.id, customer_property_id=link.id, expected_revision=revision)
        with pytest.raises(RuntimeError), db_session.begin_nested():
            drafts.select_property(chat.id, customer_property_id=link.id, expected_revision=0)
            raise RuntimeError("Rollback")
        assert chat.selected_customer_property_id is None and chat.booking_revision == 0


def test_concurrent_edits_accept_one_batch_per_revision(fresh_postgres_engine, booking_configuration):
    engine = fresh_postgres_engine
    with Session(engine) as session, session.begin():
        _publish(session, booking_configuration)
        customer_id = _customer_property(session, uuid4().hex).customer_id
        chat_id = ConversationRepository(session, customer_id=customer_id).create().id

    ready = Barrier(2, timeout=10)

    def save(count):
        with Session(engine) as session, session.begin():
            service = BookingDraftService(session, customer_id=customer_id)
            ready.wait()
            try:
                return service.update(chat_id, _edit(0, "bathroom_count", count)).draft.bathroom_count
            except BookingRevisionConflict:
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, [1, 2]))
    assert results.count(None) == 1
    with Session(engine) as session:
        chat = session.get(Conversation, chat_id)
        assert chat.booking_revision == 1
        assert chat.booking_draft == {"bathroom_count": next(value for value in results if value is not None)}
