"""Conversation operations for a customer or guest verified by the caller."""

from collections.abc import Callable
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.repositories.conversation import DEFAULT_PAGE_SIZE, ConversationRepository
from backend_core.repositories.message import MessageRepository
from backend_core.schemas.booking_draft import BookingDraftUpdate
from backend_core.schemas.conversation import (
    ConversationHistory,
    ConversationSummary,
    ConversationTurn,
    JoyReply,
    MessageResult,
    PendingTurn,
)
from backend_core.services.booking_draft_service import BookingDraftService


class ConversationService:
    """Use exactly one ID from require_customer() or require_guest() per operation."""

    def __init__(self, session_factory: Callable[[], Session]):
        self._session_factory = session_factory

    def create_conversation(
        self, *, customer_id: UUID | None = None, guest_session_id: UUID | None = None,
    ) -> ConversationSummary:
        with self._session_factory() as session, session.begin():
            conversations = ConversationRepository(session, customer_id=customer_id, guest_session_id=guest_session_id)
            return ConversationSummary.model_validate(conversations.create())

    def list_conversations(
        self, *, customer_id: UUID | None = None, guest_session_id: UUID | None = None,
        limit: int = DEFAULT_PAGE_SIZE, offset: int = 0,
    ) -> list[ConversationSummary]:
        with self._session_factory() as session, session.begin():
            conversations = ConversationRepository(session, customer_id=customer_id, guest_session_id=guest_session_id)
            page = conversations.list_conversations(limit=limit, offset=offset)
            return [ConversationSummary.model_validate(chat) for chat in page]

    @staticmethod
    def _text_content(text: str) -> dict:
        if not isinstance(text, str) or not text.strip() or "\x00" in text:
            raise ValueError("Message text is required")
        return {"blocks": [{"type": "text", "text": text}]}

    def submit_message(
        self, conversation_id: UUID, *, text: str, client_message_key: str,
        customer_id: UUID | None = None, guest_session_id: UUID | None = None,
        reply_to_message_id: UUID | None = None,
    ) -> MessageResult:
        """Record a standalone guest or customer message without invoking Joy."""
        if client_message_key is None:
            raise ValueError("A client message key is required")
        with self._session_factory() as session, session.begin():
            messages = MessageRepository(session, customer_id=customer_id, guest_session_id=guest_session_id)
            message = messages.append(
                conversation_id, role="customer", content_json=self._text_content(text),
                client_message_key=client_message_key, reply_to_message_id=reply_to_message_id,
            )
            return MessageResult.model_validate(message)

    def start_turn(
        self, conversation_id: UUID, *, text: str, client_message_key: str,
        customer_id: UUID | None = None, guest_session_id: UUID | None = None,
        reply_to_message_id: UUID | None = None, history_limit: int = DEFAULT_PAGE_SIZE,
    ) -> PendingTurn | ConversationTurn:
        """Commit the message before Joy runs, or return both saved messages on retry."""
        with self._session_factory() as session, session.begin():
            messages = MessageRepository(session, customer_id=customer_id, guest_session_id=guest_session_id)
            turn = messages.start_turn(
                conversation_id, content_json=self._text_content(text),
                client_message_key=client_message_key, reply_to_message_id=reply_to_message_id,
            )
            if turn.reply is not None:
                return ConversationTurn(customer_message=turn.customer, assistant_message=turn.reply)
            return PendingTurn(
                history=messages.list_recent_messages(conversation_id, limit=history_limit),
                booking_draft=turn.conversation.booking_draft,
                booking_revision=turn.conversation.booking_revision,
            )

    def save_assistant_reply(
        self, conversation_id: UUID, customer_message_id: UUID, *, reply: JoyReply,
        booking_update: BookingDraftUpdate | None = None,
        customer_id: UUID | None = None, guest_session_id: UUID | None = None,
    ) -> ConversationTurn:
        """Commit the first reply and its staged changes together. Replays are read-only."""
        reply = JoyReply.model_validate(reply)
        content = self._text_content(reply.text)
        content["action"] = reply.action
        with self._session_factory() as session, session.begin():
            messages = MessageRepository(session, customer_id=customer_id, guest_session_id=guest_session_id)
            turn = messages.save_assistant_reply(
                conversation_id, customer_message_id, content_json=content,
            )
            if not turn.replayed and booking_update is not None:
                drafts = BookingDraftService(session, customer_id=customer_id, guest_session_id=guest_session_id)
                drafts.update(conversation_id, booking_update)
            return ConversationTurn(customer_message=turn.customer, assistant_message=turn.reply)

    def get_history(
        self, conversation_id: UUID, *, customer_id: UUID | None = None, guest_session_id: UUID | None = None,
        after_sequence: int = 0, limit: int = DEFAULT_PAGE_SIZE,
    ) -> ConversationHistory:
        with self._session_factory() as session, session.begin():
            conversations = ConversationRepository(session, customer_id=customer_id, guest_session_id=guest_session_id)
            messages = MessageRepository(session, customer_id=customer_id, guest_session_id=guest_session_id)
            # Distinguish a conversation with no messages from one the caller cannot access.
            conversation = conversations.get(conversation_id)
            page = messages.list_messages(conversation_id, after_sequence=after_sequence, limit=limit)
            return ConversationHistory(conversation=conversation, messages=page)

    def close_conversation(
        self, conversation_id: UUID, *, customer_id: UUID | None = None, guest_session_id: UUID | None = None,
    ) -> ConversationSummary:
        with self._session_factory() as session, session.begin():
            conversations = ConversationRepository(session, customer_id=customer_id, guest_session_id=guest_session_id)
            return ConversationSummary.model_validate(conversations.close(conversation_id))
