"""Conversation operations for a customer or guest verified by the caller."""

from collections.abc import Callable
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.repositories.conversation import DEFAULT_PAGE_SIZE, ConversationRepository
from backend_core.repositories.message import MessageRepository
from backend_core.schemas.conversation import ConversationHistory, ConversationSummary, MessageResult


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

    def submit_message(
        self, conversation_id: UUID, *, text: str, client_message_key: str,
        customer_id: UUID | None = None, guest_session_id: UUID | None = None,
        reply_to_message_id: UUID | None = None,
    ) -> MessageResult:
        """Guests and customers submit text. Only backend code can write Joy's replies."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Message text is required")
        if client_message_key is None:
            raise ValueError("A client message key is required")
        if reply_to_message_id is not None and not isinstance(reply_to_message_id, UUID):
            raise TypeError("Reply target must be a message ID")

        with self._session_factory() as session, session.begin():
            messages = MessageRepository(session, customer_id=customer_id, guest_session_id=guest_session_id)
            message = messages.append(
                conversation_id, role="customer", content_json={"blocks": [{"type": "text", "text": text}]},
                client_message_key=client_message_key, reply_to_message_id=reply_to_message_id,
            )
            return MessageResult.model_validate(message)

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
