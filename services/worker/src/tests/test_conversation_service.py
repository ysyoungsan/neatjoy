"""Guest and customer conversations across independent service transactions."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from backend_core.db.models import CustomerProperty
from backend_core.repositories.conversation import BookingRevisionConflict, ConversationClosed
from backend_core.repositories.message import MessageConflict, MessageRepository
from backend_core.schemas.conversation import ConversationTurn, JoyReply, PendingTurn
from backend_core.services.conversation_service import ConversationService

from .test_conversation_repositories import _customer, _guest, _saved_property, owner


@pytest.fixture
def service(sessions):
    return ConversationService(sessions)


def test_property_options_and_selection_are_scoped_to_one_customer_and_open_chat(service, sessions):
    customer_id, other_id = _customer(sessions), _customer(sessions)
    chat = service.create_conversation(customer_id=customer_id)
    assert service.list_properties(chat.id, customer_id=customer_id).properties == []
    with sessions() as session, session.begin():
        second = _saved_property(session, customer_id, "2 Test St").id
        link = _saved_property(session, customer_id)
        first, address = link.id, link.property_id
        shared = CustomerProperty(customer_id=other_id, property_id=address, role="owner")
        session.add(shared)
        session.flush()
        foreign = shared.id

    options = service.list_properties(chat.id, customer_id=customer_id)
    assert options.booking_revision == 0 and options.selected_customer_property_id is None
    assert [p.customer_property_id for p in options.properties] == [first, second]
    assert "Private" not in options.model_dump_json()
    with pytest.raises(PermissionError):
        service.list_properties(chat.id, customer_id=other_id)
    for customer, selection in [
        (customer_id, foreign), (customer_id, address), (customer_id, uuid4()), (other_id, foreign),
    ]:
        with pytest.raises(PermissionError):
            service.select_property(chat.id, customer_id=customer, customer_property_id=selection, booking_revision=0)
    assert service.list_properties(chat.id, customer_id=customer_id) == options

    choice = dict(customer_id=customer_id, customer_property_id=first)
    saved = service.select_property(chat.id, **choice, booking_revision=0)
    assert saved.booking_revision == 1
    assert service.select_property(chat.id, **choice, booking_revision=1) == saved
    page = service.list_properties(chat.id, customer_id=customer_id, limit=1, offset=1)
    assert page.properties == options.properties[1:]
    assert page.selected_customer_property_id == first and page.booking_revision == 1
    service.close_conversation(chat.id, customer_id=customer_id)
    with pytest.raises(ConversationClosed):
        service.list_properties(chat.id, customer_id=customer_id)
    with pytest.raises(ConversationClosed):
        service.select_property(chat.id, **choice, booking_revision=2)


def test_competing_property_selections_cannot_overwrite_each_other(fresh_postgres_engine):
    sessions = partial(Session, fresh_postgres_engine)
    service = ConversationService(sessions)
    customer_id = _customer(sessions)
    chat = service.create_conversation(customer_id=customer_id)
    with sessions() as session, session.begin():
        links = [_saved_property(session, customer_id, street).id for street in ("1 Test St", "2 Test St")]
    ready = Barrier(2, timeout=10)

    def choose(link):
        ready.wait()
        try:
            return service.select_property(
                chat.id, customer_id=customer_id, customer_property_id=link, booking_revision=0,
            )
        except BookingRevisionConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(choose, links))
    assert results.count(None) == 1
    saved = service.list_properties(chat.id, customer_id=customer_id)
    assert saved.booking_revision == 1
    assert saved.selected_customer_property_id == next(r.selected_customer_property_id for r in results if r)


def test_create_send_read_and_close(service, owner):
    chat = service.create_conversation(**owner)
    assert chat.status == "open"
    assert service.list_conversations(**owner) == [chat]
    assert service.get_history(chat.id, **owner).messages == []
    assert set(chat.model_dump()) == {"id", "status", "created_at"}

    request = dict(text="Is Friday available?", client_message_key="first")
    sent = service.submit_message(chat.id, **request, **owner)
    assert sent.role == "customer" and sent.sequence_no == 1
    assert sent.conversation_id == chat.id
    assert sent.content_json == {"blocks": [{"type": "text", "text": request["text"]}]}
    assert service.submit_message(chat.id, **request, **owner) == sent
    with pytest.raises(MessageConflict, match="different message"):
        service.submit_message(chat.id, text="Changed", client_message_key="first", **owner)

    closed = service.close_conversation(chat.id, **owner)
    assert closed.status == "closed"
    assert service.close_conversation(chat.id, **owner) == closed
    assert service.submit_message(chat.id, **request, **owner) == sent
    with pytest.raises(MessageConflict, match="closed"):
        service.submit_message(chat.id, text="Another message", client_message_key="second", **owner)
    history = service.get_history(chat.id, **owner)
    assert history.conversation == closed
    assert history.messages == [sent]


def test_history_pages_hide_internal_messages_and_support_replies(service, sessions, owner):
    chat = service.create_conversation(**owner)
    other = service.create_conversation(**owner)
    pages = [service.list_conversations(**owner, limit=1, offset=i) for i in range(2)]
    assert pages[0] + pages[1] == service.list_conversations(**owner)
    with sessions() as session, session.begin():
        messages = MessageRepository(session, **owner)
        messages.append(chat.id, role="system", content_json={"text": "Internal"})
        greeting_id = messages.append(chat.id, role="assistant", content_json={"text": "Hello"}).id

    request = dict(text="Hi", client_message_key="reply", reply_to_message_id=greeting_id)
    with pytest.raises(MessageConflict, match="Reply target"):
        service.submit_message(other.id, **request, **owner)
    reply = service.submit_message(chat.id, **request, **owner)
    assert reply.reply_to_message_id == greeting_id
    first = service.get_history(chat.id, **owner, limit=1)
    assert len(first.messages) == 1 and first.messages[0].id == greeting_id
    rest = service.get_history(chat.id, **owner, after_sequence=first.messages[0].sequence_no)
    assert rest.messages == [reply]
    assert "Internal" not in service.get_history(chat.id, **owner).model_dump_json()


def test_other_guests_and_customers_have_no_access(service, sessions, owner):
    chat = service.create_conversation(**owner)
    for stranger in ({"customer_id": _customer(sessions)}, {"guest_session_id": _guest(sessions).guest_session_id}):
        assert service.list_conversations(**stranger) == []
        with pytest.raises(PermissionError):
            service.get_history(chat.id, **stranger)
        with pytest.raises(PermissionError):
            service.submit_message(chat.id, text="Hi", client_message_key="first", **stranger)
        with pytest.raises(PermissionError):
            service.close_conversation(chat.id, **stranger)
    assert service.get_history(chat.id, **owner).conversation == chat
    assert service.get_history(chat.id, **owner).messages == []


def test_sign_in_transfers_history_and_ends_guest_access(service, sessions):
    guest = _guest(sessions)
    owner_id = guest.guest_session_id
    chat = service.create_conversation(guest_session_id=owner_id)
    first = service.submit_message(chat.id, text="Hi", client_message_key="one", guest_session_id=owner_id)
    customer_id = _customer(sessions, guest.token)
    with pytest.raises(PermissionError):
        service.get_history(chat.id, guest_session_id=owner_id)
    second = service.submit_message(chat.id, text="Again", client_message_key="two", customer_id=customer_id)
    assert service.get_history(chat.id, customer_id=customer_id).messages == [first, second]


def test_rejects_missing_or_ambiguous_owner(service):
    with pytest.raises(ValueError):
        service.create_conversation()
    with pytest.raises(ValueError):
        service.create_conversation(customer_id=uuid4(), guest_session_id=uuid4())


@pytest.mark.parametrize("text, key", [("  ", "one"), ({"role": "system"}, "one"), ("Hi", None), ("Hi", "")])
def test_invalid_submission_does_not_add_a_message(service, sessions, text, key):
    customer_id = _customer(sessions)
    chat = service.create_conversation(customer_id=customer_id)
    with pytest.raises(ValueError):
        service.submit_message(chat.id, text=text, client_message_key=key, customer_id=customer_id)
    assert service.get_history(chat.id, customer_id=customer_id).messages == []


def test_retry_before_and_after_a_reply(service, owner):
    chat = service.create_conversation(**owner)
    request = dict(text="Can I get a quote?", client_message_key="quote")
    pending = service.start_turn(chat.id, **request, **owner)
    assert isinstance(pending, PendingTurn)
    question = pending.customer_message
    assert pending.history == [question] == service.get_history(chat.id, **owner).messages

    # If generation times out, the same submission can continue the turn.
    assert service.start_turn(chat.id, **request, **owner) == pending
    with pytest.raises(MessageConflict, match="unanswered"):
        service.start_turn(chat.id, text="More", client_message_key="other", **owner)
    with pytest.raises(MessageConflict, match="different message"):
        service.start_turn(chat.id, text="Changed", client_message_key="quote", **owner)

    reply = (JoyReply(text="Please sign in first.", action="request_sign_in") if "guest_session_id" in owner
             else JoyReply(text="How many bathrooms?", action="none"))
    turn = service.save_assistant_reply(chat.id, question.id, reply=reply, **owner)
    assert isinstance(turn, ConversationTurn)
    assert turn.customer_message == question
    answer = turn.assistant_message
    assert answer.role == "assistant" and answer.client_message_key is None
    assert answer.reply_to_message_id == question.id
    assert answer.content_json == {
        "blocks": [{"type": "text", "text": reply.text}], "action": reply.action,
    }
    assert service.start_turn(chat.id, **request, **owner) == turn
    assert service.get_history(chat.id, **owner).messages == [question, answer]

    # A guest can keep chatting after declining sign-in. An older retry stays paired.
    follow_up = dict(text="Maybe later", client_message_key="later", reply_to_message_id=answer.id)
    next_turn = service.start_turn(chat.id, **follow_up, **owner)
    assert next_turn.customer_message.reply_to_message_id == answer.id
    with pytest.raises(MessageConflict, match="different message"):
        service.start_turn(chat.id, text="Maybe later", client_message_key="later", **owner)
    assert service.start_turn(chat.id, **request, **owner) == turn
    late = JoyReply(text="Late answer", action="none")
    assert service.save_assistant_reply(chat.id, question.id, reply=late, **owner) == turn
    service.close_conversation(chat.id, **owner)
    assert service.start_turn(chat.id, **request, **owner) == turn
    with pytest.raises(MessageConflict, match="closed"):
        service.start_turn(chat.id, **follow_up, **owner)
    with pytest.raises(MessageConflict, match="closed"):
        service.save_assistant_reply(chat.id, next_turn.customer_message.id, reply=reply, **owner)


def test_actions_match_the_verified_visitor_and_do_not_modify_properties(service, owner):
    chat = service.create_conversation(**owner)
    pending = service.start_turn(chat.id, text="Can I add a property?", client_message_key="address", **owner)
    target = pending.customer_message.id
    customer = "customer_id" in owner
    invalid = ["request_sign_in"] if customer else ["select_property", "register_property", "review_booking"]
    for action in invalid:
        with pytest.raises(ValueError, match="authenticated"):
            service.save_assistant_reply(
                chat.id, target, reply=JoyReply(text="Invalid", action=action), expected_booking_revision=0, **owner,
            )
    assert service.get_history(chat.id, **owner).messages == [pending.customer_message]
    if customer:
        reply = JoyReply(text="Add an address", action="register_property")
        with pytest.raises(ValueError, match="revision"):
            service.save_assistant_reply(chat.id, target, reply=reply, **owner)
        saved = service.save_assistant_reply(chat.id, target, reply=reply, expected_booking_revision=0, **owner)
        assert saved.assistant_message.content_json == {
            "blocks": [{"type": "text", "text": reply.text}], "action": "register_property", "booking_revision": 0,
        }
        assert service.list_properties(chat.id, **owner).properties == []


def test_recent_turn_history_limits_visible_messages_in_order(service, sessions, owner):
    chat = service.create_conversation(**owner)
    first = service.start_turn(chat.id, text="Hi", client_message_key="one", **owner)
    turn = service.save_assistant_reply(
        chat.id, first.customer_message.id, reply=JoyReply(text="Hello", action="none"), **owner,
    )
    with sessions() as session, session.begin():
        MessageRepository(session, **owner).append(chat.id, role="system", content_json={"text": "Private"})
    request = dict(text="Thanks", client_message_key="two")
    for limit in (0, -1, True):
        with pytest.raises(ValueError, match="limit"):
            service.start_turn(chat.id, **request, history_limit=limit, **owner)
    assert service.get_history(chat.id, **owner).messages == [first.customer_message, turn.assistant_message]
    pending = service.start_turn(chat.id, **request, history_limit=2, **owner)
    assert pending.history == [turn.assistant_message, pending.customer_message]
    assert pending.customer_message.sequence_no == 4
    assert service.start_turn(chat.id, **request, history_limit=1, **owner).history == [pending.customer_message]


def test_replies_require_the_correct_conversation_owner_and_customer_message(service, sessions, owner):
    chat = service.create_conversation(**owner)
    other = service.create_conversation(**owner)
    request = dict(text="Private", client_message_key="one")
    first = service.start_turn(chat.id, **request, **owner).customer_message
    other_message = service.start_turn(other.id, **request, **owner).customer_message
    reply = JoyReply(text="Hello", action="none")
    stranger = {"customer_id": _customer(sessions)}
    with pytest.raises(PermissionError):
        service.save_assistant_reply(chat.id, first.id, reply=reply, **stranger)
    with sessions() as session, session.begin():
        internal_id = MessageRepository(session, **owner).append(
            chat.id, role="system", content_json={}, reply_to_message_id=first.id,
        ).id
    for target in (other_message.id, internal_id, uuid4()):
        with pytest.raises(MessageConflict, match="Reply target"):
            service.save_assistant_reply(chat.id, target, reply=reply, **owner)
    turn = service.save_assistant_reply(chat.id, first.id, reply=reply, **owner)
    with pytest.raises(MessageConflict, match="Reply target"):
        service.save_assistant_reply(chat.id, turn.assistant_message.id, reply=reply, **owner)
    with pytest.raises(PermissionError):
        service.start_turn(chat.id, **request, **stranger)


def test_sign_in_during_generation_requires_customer_retry(service, sessions):
    guest = _guest(sessions)
    chat = service.create_conversation(guest_session_id=guest.guest_session_id)
    request = dict(text="Hello", client_message_key="hello")
    pending = service.start_turn(chat.id, **request, guest_session_id=guest.guest_session_id)
    customer_id = _customer(sessions, guest.token)
    reply = JoyReply(text="Welcome", action="none")
    with pytest.raises(PermissionError):
        service.save_assistant_reply(
            chat.id, pending.customer_message.id, reply=reply, guest_session_id=guest.guest_session_id,
        )
    assert service.start_turn(chat.id, **request, customer_id=customer_id) == pending
    turn = service.save_assistant_reply(chat.id, pending.customer_message.id, reply=reply, customer_id=customer_id)
    assert service.start_turn(chat.id, **request, customer_id=customer_id) == turn


@pytest.mark.parametrize("invalid", [
    {"text": " "}, {"text": "\x00"}, {"text": 123}, {"action": "book"}, {"role": "system"},
])
def test_invalid_joy_output_is_rejected(invalid):
    with pytest.raises(ValidationError):
        JoyReply.model_validate({"text": "Hello", "action": "none"} | invalid)


def test_concurrent_turn_retries_save_one_question_and_one_reply(fresh_postgres_engine):
    sessions = partial(Session, fresh_postgres_engine)
    service = ConversationService(sessions)
    owner = {"customer_id": _customer(sessions)}
    chat = service.create_conversation(**owner)
    ready = Barrier(2, timeout=10)

    def retry(text):
        ready.wait()
        pending = service.start_turn(chat.id, text="Hi", client_message_key="one", **owner)
        ready.wait()
        return service.save_assistant_reply(
            chat.id, pending.customer_message.id, reply=JoyReply(text=text, action="none"), **owner,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(retry, ["Hello", "Welcome"])
    assert first == second
    assert service.get_history(chat.id, **owner).messages == [first.customer_message, first.assistant_message]

    def start(key):
        ready.wait()
        try:
            return service.start_turn(chat.id, text=key, client_message_key=key, **owner)
        except MessageConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, ["two", "three"]))
    assert results.count(None) == 1
    pending = next(result for result in results if result is not None)
    assert pending.history == [first.customer_message, first.assistant_message, pending.customer_message]
