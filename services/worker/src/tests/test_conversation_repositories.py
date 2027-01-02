"""Conversation and message ownership against PostgreSQL as neatjoy_app."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier
from time import time
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import JSON, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend_core.db.models import Conversation, CustomerProperty, GuestSession, Message, Property
from backend_core.repositories.conversation import ConversationRepository
from backend_core.repositories.message import MessageConflict, MessageRepository
from backend_core.schemas.authentication import VerifiedIdentity
from backend_core.services.authentication_service import AuthenticationService
from backend_core.services.guest_session_service import GuestSessionService


def _customer(sessions, guest_token=None):
    identity = VerifiedIdentity(uuid4(), f"{uuid4()}@example.test", "aal1", frozenset({"otp"}), int(time()) + 300)
    auth = AuthenticationService(sessions, Mock(return_value=identity))
    return auth.complete_customer_sign_in("verified", name="Alex", guest_token=guest_token)


def _guest(sessions):
    return GuestSessionService(sessions, idle_timeout_seconds=86400).start_session()


def _saved_property(session, customer_id, street_address="1 Test St", *, postcode="2000"):
    address = Property(
        street_address=street_address, suburb="Test", postcode=postcode, region="NSW", access_notes="Private",
    )
    session.add(address)
    session.flush()
    link = CustomerProperty(customer_id=customer_id, property_id=address.id, role="tenant")
    session.add(link)
    session.flush()
    return link


@pytest.fixture(params=["guest", "customer"])
def owner(request, sessions):
    if request.param == "guest":
        return {"guest_session_id": _guest(sessions).guest_session_id}
    return {"customer_id": _customer(sessions)}


@pytest.mark.parametrize("repository", [ConversationRepository, MessageRepository])
def test_requires_exactly_one_verified_owner(db_session, repository):
    with pytest.raises(ValueError):
        repository(db_session)
    with pytest.raises(ValueError):
        repository(db_session, customer_id=uuid4(), guest_session_id=uuid4())
    with pytest.raises(TypeError):
        repository(db_session, customer_id="unverified")


def test_creation_checks_owner_and_uses_the_callers_transaction(db_session, sessions):
    customer_id = _customer(sessions)
    chats = ConversationRepository(db_session, customer_id=customer_id)
    with pytest.raises(RuntimeError, match="transaction"):
        chats.create()
    db_session.begin()
    with pytest.raises(PermissionError):
        ConversationRepository(db_session, customer_id=uuid4()).create()
    chat_id = chats.create().id
    MessageRepository(db_session, customer_id=customer_id).append(chat_id, role="customer", content_json={})
    db_session.rollback()
    with db_session.begin():
        assert chats.list_conversations() == []
        assert db_session.scalar(select(Message.id).where(Message.conversation_id == chat_id)) is None


def test_booking_draft_defaults_and_clear_on_close(db_session, owner):
    chats = ConversationRepository(db_session, **owner)
    draft = {"bathroom_count": 2, "assessment": {"bathrooms": [{"answers": {}}]}}
    with db_session.begin():
        chat = chats.create()
        assert chat.booking_draft is None
        assert chat.selected_customer_property_id is None
        assert chat.booking_revision == 0
        chat.booking_draft = draft
        chat.booking_revision = 1
        db_session.flush()
        db_session.refresh(chat)
        assert chat.booking_draft == draft

        chats.close(chat.id)
        assert chats.close(chat.id).booking_revision == 2
        assert db_session.scalar(select(Conversation.booking_draft.is_(None)).where(Conversation.id == chat.id))


@pytest.mark.parametrize("value", [[], "invalid", 1, JSON.NULL])
def test_booking_draft_requires_a_json_object_or_sql_null(db_session, sessions, value):
    chats = ConversationRepository(db_session, customer_id=_customer(sessions))
    with pytest.raises(IntegrityError) as error, db_session.begin():
        chats.create().booking_draft = value
    assert error.value.orig.diag.constraint_name == "ck_conversations_booking_draft"


@pytest.mark.parametrize("revision", [-1, None])
def test_booking_revision_requires_a_nonnegative_integer(db_session, sessions, revision):
    chats = ConversationRepository(db_session, customer_id=_customer(sessions))
    with pytest.raises(IntegrityError) as error, db_session.begin():
        chats.create().booking_revision = revision
    if revision is None:
        assert error.value.orig.sqlstate == "23502"
        assert error.value.orig.diag.column_name == "booking_revision"
    else:
        assert error.value.orig.diag.constraint_name == "ck_conversations_booking_revision"


def test_property_selection_requires_the_customers_own_link_even_at_a_shared_address(db_session, sessions):
    customer_id, other_id = _customer(sessions), _customer(sessions)
    guest_id = _guest(sessions).guest_session_id
    with db_session.begin():
        own = _saved_property(db_session, customer_id)
        other = CustomerProperty(customer_id=other_id, property_id=own.property_id, role="owner")
        db_session.add(other)
        db_session.flush()

        chats = ConversationRepository(db_session, customer_id=customer_id)
        chat = chats.create()
        chat.selected_customer_property_id = own.id
        db_session.flush()
        db_session.refresh(chat)
        assert chat.selected_customer_property_id == own.id

        with pytest.raises(IntegrityError) as error, db_session.begin_nested():
            chat.selected_customer_property_id = other.id
        assert error.value.orig.diag.constraint_name == "fk_conversations_selected_customer_property"

        with pytest.raises(IntegrityError) as error, db_session.begin_nested():
            guest = ConversationRepository(db_session, guest_session_id=guest_id).create()
            guest.selected_customer_property_id = own.id
        assert error.value.orig.diag.constraint_name == "ck_conversations_property_requires_customer"
        assert chats.close(chat.id).selected_customer_property_id is None


def test_owner_can_read_and_close_but_cannot_append_after_closure(db_session, owner):
    conversations = ConversationRepository(db_session, **owner)
    messages = MessageRepository(db_session, **owner)
    with db_session.begin():
        chat = conversations.create()
        assert chat.status == "open" and conversations.get(chat.id) is chat
        assert conversations.list_conversations() == [chat]
        request = dict(role="customer", content_json={"text": "Hello"}, client_message_key="m1")
        question = messages.append(chat.id, **request)
        internal = messages.append(chat.id, role="system", content_json={"text": "Private"})
        answer = messages.append(
            chat.id, role="assistant", content_json={"text": "Hi"}, reply_to_message_id=question.id,
        )
        assert [question.sequence_no, internal.sequence_no, answer.sequence_no] == [1, 2, 3]
        assert messages.get(chat.id, internal.id) is None
        assert messages.list_messages(chat.id, limit=1) == [question]
        assert messages.list_messages(chat.id, after_sequence=1) == [answer]
        assert messages.list_recent_messages(chat.id, limit=1) == [answer]
        assert messages.get_assistant_reply(chat.id, question.id) is answer
        assert messages.append(
            chat.id, role="assistant", content_json={"text": "Retry"}, reply_to_message_id=question.id,
        ) is answer
        assert messages.get(chat.id, answer.id).reply_to_message_id == question.id
        with pytest.raises(ValueError, match="Reply target"):
            messages.append(chat.id, role="customer", content_json={}, reply_to_message_id=internal.id)

        assert conversations.close(chat.id).status == "closed"
        assert conversations.close(chat.id).status == "closed"
        with pytest.raises(ValueError, match="closed"):
            messages.append(chat.id, role="assistant", content_json={"text": "Late"})
        assert messages.append(chat.id, **request) is question
        assert messages.list_messages(chat.id) == [question, answer]


def test_other_guests_and_customers_cannot_access_even_cached_rows(db_session, sessions, owner):
    strangers = [{"guest_session_id": _guest(sessions).guest_session_id}, {"customer_id": _customer(sessions)}]
    with db_session.begin():
        chat = ConversationRepository(db_session, **owner).create()
        message = MessageRepository(db_session, **owner).append(
            chat.id, role="customer", content_json={"text": "Private"}, client_message_key="first",
        )
        MessageRepository(db_session, **owner).save_assistant_reply(chat.id, message.id, content_json={"text": "Hi"})
        for stranger in strangers:
            conversations = ConversationRepository(db_session, **stranger)
            messages = MessageRepository(db_session, **stranger)
            assert conversations.list_conversations() == []
            assert messages.get(chat.id, message.id) is None
            assert messages.list_messages(chat.id) == []
            assert messages.list_recent_messages(chat.id) == []
            assert messages.get_assistant_reply(chat.id, message.id) is None
            with pytest.raises(PermissionError):
                conversations.get(chat.id)
            with pytest.raises(PermissionError):
                conversations.close(chat.id)
            with pytest.raises(PermissionError):
                messages.append(chat.id, role="customer", content_json={"text": "Private"}, client_message_key="first")
        assert chat.status == "open"


def test_replies_and_client_keys_are_scoped_to_one_conversation(db_session, owner):
    with db_session.begin():
        conversations = ConversationRepository(db_session, **owner)
        messages = MessageRepository(db_session, **owner)
        first, second = conversations.create(), conversations.create()
        pages = [conversations.list_conversations(limit=1, offset=i)[0] for i in range(2)]
        assert {chat.id for chat in pages} == {first.id, second.id}
        prompt = messages.append(first.id, role="assistant", content_json={"text": "Ready?"})
        request = dict(role="customer", content_json={"ok": True}, client_message_key="same-key")
        sent = messages.append(first.id, **request)
        assert messages.append(first.id, **request) is sent
        assert messages.append(second.id, **request).sequence_no == 1
        assert messages.get(second.id, sent.id) is None
        with pytest.raises(ValueError, match="different message"):
            messages.append(first.id, **(request | {"content_json": {"ok": 1}}))
        with pytest.raises(ValueError, match="different message"):
            messages.append(first.id, reply_to_message_id=prompt.id, **request)
        with pytest.raises(ValueError, match="Reply target"):
            messages.append(second.id, role="assistant", content_json={}, reply_to_message_id=sent.id)
        assert messages.list_messages(first.id) == [prompt, sent]


def test_older_unanswered_messages_cannot_displace_a_newer_turn(db_session, owner):
    with db_session.begin():
        chat = ConversationRepository(db_session, **owner).create()
        messages = MessageRepository(db_session, **owner)
        first = dict(content_json={"text": "Hello"}, client_message_key="first")
        old = messages.append(chat.id, role="customer", **first)
        current = messages.append(chat.id, role="customer", content_json={"text": "Newer"}, client_message_key="next")
        with pytest.raises(MessageConflict, match="superseded"):
            messages.start_turn(chat.id, **first)
        with pytest.raises(MessageConflict, match="Reply target"):
            messages.save_assistant_reply(chat.id, old.id, content_json={"text": "Late"})
        assert messages.list_recent_messages(chat.id) == [old, current]


@pytest.mark.parametrize("role, key", [("owner", None), ("customer", " "), ("customer", "k" * 151), ("assistant", "k")])
def test_rejects_invalid_roles_and_client_keys(db_session, role, key):
    with db_session.begin(), pytest.raises(ValueError):
        MessageRepository(db_session, customer_id=uuid4()).append(
            uuid4(), role=role, content_json={}, client_message_key=key,
        )


@pytest.mark.parametrize("change", ["expired", "revoked", "transferred"])
def test_guest_access_ends_immediately_even_with_a_known_session_id(sessions, change):
    guest = _guest(sessions)
    with sessions() as session, session.begin():
        chats = ConversationRepository(session, guest_session_id=guest.guest_session_id)
        messages = MessageRepository(session, guest_session_id=guest.guest_session_id)
        chat_id = chats.create().id
        message_id = messages.append(chat_id, role="customer", content_json={"text": "Hello"}).id
    if change == "transferred":
        customer_id = _customer(sessions, guest.token)
    elif change == "revoked":
        GuestSessionService(sessions, idle_timeout_seconds=86400).revoke_session(guest.token)
    else:
        with sessions() as session, session.begin():
            session.get(GuestSession, guest.guest_session_id).expires_at = func.clock_timestamp()

    with sessions() as session, session.begin():
        chats = ConversationRepository(session, guest_session_id=guest.guest_session_id)
        messages = MessageRepository(session, guest_session_id=guest.guest_session_id)
        assert chats.list_conversations() == []
        assert messages.get(chat_id, message_id) is None
        assert messages.list_messages(chat_id) == []
        assert messages.list_recent_messages(chat_id) == []
        with pytest.raises(PermissionError):
            chats.create()
        with pytest.raises(PermissionError):
            chats.close(chat_id)
        with pytest.raises(PermissionError):
            messages.append(chat_id, role="customer", content_json={})
        with pytest.raises(PermissionError):
            messages.save_assistant_reply(chat_id, message_id, content_json={"text": "Late"})
        if change == "transferred":
            assert ConversationRepository(session, customer_id=customer_id).get(chat_id).customer_id == customer_id
            assert MessageRepository(session, customer_id=customer_id).get(chat_id, message_id).id == message_id


def test_concurrent_appends_keep_order_and_deduplicate_retries(fresh_postgres_engine):
    sessions = partial(Session, fresh_postgres_engine)
    customer_id = _customer(sessions)
    with sessions() as session, session.begin():
        chat_id = ConversationRepository(session, customer_id=customer_id).create().id
    ready = Barrier(3, timeout=10)

    def send(key):
        with sessions() as session, session.begin():
            ready.wait()
            return MessageRepository(session, customer_id=customer_id).append(
                chat_id, role="customer", client_message_key=key, content_json={"text": key},
            ).id

    with ThreadPoolExecutor(max_workers=3) as pool:
        first, retry, other = pool.map(send, ["a", "a", "b"])
    assert first == retry and other != first
    with sessions() as session:
        assert list(session.scalars(
            select(Message.sequence_no).where(Message.conversation_id == chat_id).order_by(Message.sequence_no)
        )) == [1, 2]


def test_concurrent_guest_creation_and_sign_in_leave_no_orphan_conversation(fresh_postgres_engine):
    sessions = partial(Session, fresh_postgres_engine)
    guest = _guest(sessions)
    ready = Barrier(2, timeout=10)

    def create_conversation():
        with sessions() as session, session.begin():
            ready.wait()
            try:
                return ConversationRepository(session, guest_session_id=guest.guest_session_id).create().id
            except PermissionError:
                return None

    with ThreadPoolExecutor(max_workers=1) as pool:
        created = pool.submit(create_conversation)
        ready.wait()
        customer_id = _customer(sessions, guest.token)
        chat_id = created.result()
    with sessions() as session:
        assert session.scalar(select(Conversation.id).where(Conversation.guest_session_id == guest.guest_session_id)) is None
        if chat_id is not None:
            assert ConversationRepository(session, customer_id=customer_id).get(chat_id).id == chat_id
