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
from backend_core.schemas.booking_draft import BookingDraftUpdate
from backend_core.schemas.conversation import JoyReply
from backend_core.services.booking_draft_service import BookingDraftService
from backend_core.services.conversation_service import ConversationService

from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_booking_workflow import _publish
from .test_conversation_repositories import _customer, _guest, owner
from .test_input_registration import _customer_property
from .test_pricing_rules import pricing_data
from .test_service_rules import catalogue


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1", reason="Requires disposable PostgreSQL",
)


def _edit(revision, key, value):
    return BookingDraftUpdate(booking_revision=revision, changes=[
        {"operation": "set", "scope": "draft", "key": key, "value": value},
    ])


def test_turn_saves_one_batch_and_replays_without_restoring_discarded_data(sessions, booking_configuration, owner):
    with sessions() as session, session.begin():
        _publish(session, booking_configuration)
    service = ConversationService(sessions)
    chat = service.create_conversation(**owner)
    request = dict(text="Two bathrooms", client_message_key="first", **owner)
    interrupted = service.start_turn(chat.id, **request)
    interrupted.stage_booking_changes(_edit(0, "bathroom_count", 1).changes)

    # A timeout after a tool call leaves only the original customer message.
    pending = service.start_turn(chat.id, **request)
    assert pending.history == [interrupted.customer_message]
    assert pending.booking_draft is pending.booking_update is None
    assert pending.booking_revision == 0
    pending.stage_booking_changes(_edit(0, "bathroom_count", 2).changes)
    pending.stage_booking_changes(_edit(0, "access_notes", "Private note").changes)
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
        pending.stage_booking_changes(_edit(0, "bathroom_count", count).changes)
        ready.wait()
        return service.save_assistant_reply(
            chat.id, pending.customer_message.id, reply=JoyReply(text=str(count), action="none"),
            booking_update=pending.booking_update, **owner,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(retry, [1, 2])
    assert first == second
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
        update = BookingDraftUpdate(booking_revision=0, changes=[
            {"operation": "set", "scope": "draft", "key": "frequency", "value": "one_off"},
            {"operation": "set", "scope": "draft", "key": "service", "value": "bathroom_cleaning"},
            {"operation": "set", "scope": "booking", "key": "access", "value": True},
            {"operation": "set", "scope": "bathroom", "bathroom_index": 0, "key": "screen", "value": False},
        ])
        result = service.update(chat.id, update)
        assert result.booking_revision == 1 and result.draft_complete
        assert not result.ready_for_confirmation
        chat.selected_customer_property_id = link.id
        chat.booking_revision += 1
        db_session.flush()
        progress = service.get_progress(chat.id)
        assert progress.ready_for_confirmation is ready
        assert "review_reasons" not in progress.model_dump_json()
        assert conversations.discard_booking(chat.id, expected_revision=2) == 3
        assert chat.selected_customer_property_id is None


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
