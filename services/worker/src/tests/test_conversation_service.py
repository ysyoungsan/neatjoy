"""Guest and customer conversations across independent service transactions."""

from uuid import uuid4

import pytest

from backend_core.repositories.message import MessageConflict, MessageRepository
from backend_core.services.conversation_service import ConversationService

from .test_conversation_repositories import _customer, _guest, owner


@pytest.fixture
def service(sessions):
    return ConversationService(sessions)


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
