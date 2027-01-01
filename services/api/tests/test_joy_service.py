from datetime import UTC, datetime
from unittest.mock import ANY, Mock
from uuid import uuid4

import pytest
from agents.exceptions import ModelBehaviorError
from openai import OpenAIError
from sqlalchemy.exc import SQLAlchemyError

from backend_core.repositories.conversation import BookingRevisionConflict
from backend_core.repositories.message import MessageConflict
from backend_core.schemas.booking_draft import BookingDraftChange, BookingDraftUpdate
from backend_core.schemas.conversation import ConversationTurn, JoyReply, MessageResult, PendingTurn
from backend_core.services.conversation_service import ConversationService
from src.agents.joy import JoyAgent
from src.services.joy_service import JoyService, JoyUnavailable


CHAT_ID = uuid4()
SUBMISSION = {"text": "Hello", "client_message_key": "first", "reply_to_message_id": uuid4()}


@pytest.fixture
def conversations():
    question = MessageResult(
        id=uuid4(), conversation_id=CHAT_ID, sequence_no=2, role="customer",
        content_json={"blocks": [{"type": "text", "text": SUBMISSION["text"]}]},
        client_message_key=SUBMISSION["client_message_key"], reply_to_message_id=SUBMISSION["reply_to_message_id"],
        created_at=datetime.now(UTC),
    )
    answer = MessageResult(
        id=uuid4(), conversation_id=CHAT_ID, sequence_no=3, role="assistant",
        content_json={"blocks": [{"type": "text", "text": "Welcome"}], "action": "none"},
        client_message_key=None, reply_to_message_id=question.id, created_at=datetime.now(UTC),
    )
    conversations = Mock(spec=ConversationService)
    conversations.start_turn.return_value = PendingTurn(history=[question])
    conversations.save_assistant_reply.return_value = ConversationTurn(
        customer_message=question, assistant_message=answer,
    )
    return conversations


@pytest.fixture
def agent():
    agent = Mock(spec=JoyAgent)
    agent.history_limit = 7
    agent.reply.return_value = JoyReply(text="Hello there", action="none")
    return agent


@pytest.mark.parametrize("guest", [True, False])
def test_submit_returns_the_persisted_turn_and_replays_without_generation(conversations, agent, guest):
    service = JoyService(conversations, agent)
    owner = {"guest_session_id": uuid4() if guest else None, "customer_id": None if guest else uuid4()}
    pending = conversations.start_turn.return_value
    saved = conversations.save_assistant_reply.return_value

    # A concurrent caller may have committed a different reply first.
    assert service.submit_message(CHAT_ID, **SUBMISSION, **owner) is saved
    conversations.start_turn.assert_called_once_with(CHAT_ID, **SUBMISSION, **owner, history_limit=7)
    conversations.start_turn.return_value = saved
    assert service.submit_message(CHAT_ID, **SUBMISSION, **owner) is saved
    agent.reply.assert_awaited_once_with(pending, is_guest=guest, booking=ANY)
    conversations.get_booking_context.assert_not_called()
    conversations.save_assistant_reply.assert_called_once_with(
        CHAT_ID, pending.customer_message.id, reply=agent.reply.return_value, booking_update=None,
        expected_booking_revision=None, **owner,
    )


def test_retry_saves_only_edits_from_the_successful_generation(conversations, agent):
    service = JoyService(conversations, agent)
    request = dict(SUBMISSION, customer_id=uuid4())
    history = conversations.start_turn.return_value.history
    initial = PendingTurn(history=history, booking_revision=2)
    retry = PendingTurn(history=history, booking_revision=3)
    conversations.start_turn.side_effect = [initial, retry]
    change = BookingDraftChange(operation="set", scope="draft", key="bathroom_count", value=2)

    async def generate(turn, *, is_guest, booking):
        if turn is initial:
            turn.stage_booking_changes([BookingDraftChange(operation="clear", scope="draft", key="frequency")])
            raise TimeoutError
        turn.stage_booking_changes([change])
        return agent.reply.return_value

    agent.reply.side_effect = generate
    with pytest.raises(JoyUnavailable):
        service.submit_message(CHAT_ID, **request)
    conversations.save_assistant_reply.assert_not_called()
    service.submit_message(CHAT_ID, **request)
    conversations.save_assistant_reply.assert_called_once_with(
        CHAT_ID, retry.customer_message.id, reply=agent.reply.return_value,
        booking_update=BookingDraftUpdate(booking_revision=3, changes=[change]),
        expected_booking_revision=None,
        customer_id=request["customer_id"], guest_session_id=None,
    )


@pytest.mark.parametrize("failure,expected", [
    (LookupError, JoyUnavailable), (ValueError, JoyUnavailable),
    (BookingRevisionConflict, BookingRevisionConflict), (MessageConflict, MessageConflict),
])
def test_failed_booking_edits_preserve_conflicts_and_do_not_auto_retry(conversations, agent, failure, expected):
    pending = conversations.start_turn.return_value
    pending.stage_booking_changes([BookingDraftChange(operation="clear", scope="draft", key="frequency")])
    conversations.save_assistant_reply.side_effect = failure("private details")
    with pytest.raises(expected) as error:
        JoyService(conversations, agent).submit_message(CHAT_ID, **SUBMISSION, guest_session_id=uuid4())
    if expected is JoyUnavailable:
        assert "private details" not in str(error.value)
    agent.reply.assert_awaited_once()
    conversations.save_assistant_reply.assert_called_once()


@pytest.mark.parametrize("failure", [TimeoutError, OpenAIError, ModelBehaviorError, ValueError])
def test_generation_failure_leaves_the_message_pending_for_an_explicit_retry(conversations, agent, failure, caplog):
    service = JoyService(conversations, agent)
    request = dict(SUBMISSION, customer_id=uuid4())
    agent.reply.side_effect = [failure("private details"), agent.reply.return_value]

    with pytest.raises(JoyUnavailable) as error:
        service.submit_message(CHAT_ID, **request)
    assert failure.__name__ in caplog.text
    assert "private details" not in str(error.value) + caplog.text
    agent.reply.assert_awaited_once()
    conversations.save_assistant_reply.assert_not_called()

    assert service.submit_message(CHAT_ID, **request) is conversations.save_assistant_reply.return_value
    assert conversations.start_turn.call_count == 2
    assert agent.reply.await_count == 2
    conversations.save_assistant_reply.assert_called_once()


@pytest.mark.parametrize("failure", [PermissionError, MessageConflict, SQLAlchemyError])
@pytest.mark.parametrize("operation", ["start_turn", "save_assistant_reply"])
def test_conversation_errors_propagate_without_retry(conversations, agent, operation, failure):
    service = JoyService(conversations, agent)
    getattr(conversations, operation).side_effect = failure("Conversation unavailable")
    with pytest.raises(failure):
        service.submit_message(CHAT_ID, **SUBMISSION, guest_session_id=uuid4())
    if operation == "start_turn":
        agent.reply.assert_not_awaited()
        conversations.save_assistant_reply.assert_not_called()
    else:
        agent.reply.assert_awaited_once()
        conversations.save_assistant_reply.assert_called_once()
