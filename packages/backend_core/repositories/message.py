"""Ordered messages scoped to a verified conversation owner."""

from typing import Literal, get_args
from uuid import UUID

from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from backend_core.db.models import Conversation, Message
from backend_core.repositories.conversation import DEFAULT_PAGE_SIZE, ConversationRepository


MessageRole = Literal["customer", "assistant", "system"]


class MessageConflict(ValueError):
    """The message conflicts with the current conversation or an earlier submission."""


class MessageRepository:
    def __init__(
        self, session: Session, *, customer_id: UUID | None = None, guest_session_id: UUID | None = None,
    ):
        self._session = session
        self._conversations = ConversationRepository(
            session, customer_id=customer_id, guest_session_id=guest_session_id,
        )

    def _visible(self, conversation_id: UUID):
        return (
            select(Message).join(Conversation)
            .where(
                self._conversations.owner_filter(),
                Message.conversation_id == conversation_id,
                Message.role.in_(("customer", "assistant")),
            )
        )

    def get(self, conversation_id: UUID, message_id: UUID) -> Message | None:
        return self._session.scalar(self._visible(conversation_id).where(Message.id == message_id))

    def list_messages(
        self, conversation_id: UUID, *, after_sequence: int = 0, limit: int = DEFAULT_PAGE_SIZE,
    ) -> list[Message]:
        if type(limit) is not int or limit < 1 or type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("Expected a positive limit and non-negative sequence")
        return list(self._session.scalars(
            self._visible(conversation_id)
            .where(Message.sequence_no > after_sequence)
            .order_by(Message.sequence_no).limit(limit)
        ))

    def append(
        self, conversation_id: UUID, *, role: MessageRole, content_json: dict,
        client_message_key: str | None = None, reply_to_message_id: UUID | None = None,
    ) -> Message:
        """The backend chooses the role. The conversation lock serialises appends and closure."""
        if role not in get_args(MessageRole) or not isinstance(content_json, dict):
            raise ValueError("Invalid message role or content")
        if client_message_key is not None and (
            role != "customer" or not isinstance(client_message_key, str)
            or not client_message_key.strip() or len(client_message_key) > Message.client_message_key.type.length
        ):
            raise ValueError("Invalid customer message key")

        conversation = self._conversations.get(conversation_id, for_update=True)
        if client_message_key is not None:
            existing = self._replay(conversation_id, client_message_key, content_json, reply_to_message_id)
            if existing is not None:
                return existing
        if conversation.status != "open":
            raise MessageConflict("Conversation is closed")
        if reply_to_message_id is not None:
            target = self._visible(conversation_id).where(Message.id == reply_to_message_id)
            if not self._session.scalar(select(target.exists())):
                raise MessageConflict("Reply target unavailable in this conversation")

        next_sequence = (
            select(func.coalesce(func.max(Message.sequence_no), 0) + 1)
            .where(Message.conversation_id == conversation_id).scalar_subquery()
        )
        return self._session.scalars(
            insert(Message).values(
                conversation_id=conversation_id, sequence_no=next_sequence, role=role,
                content_json=content_json, client_message_key=client_message_key,
                reply_to_message_id=reply_to_message_id,
            ).returning(Message)
        ).one()

    def _replay(
        self, conversation_id: UUID, key: str, content: dict, reply_to_id: UUID | None,
    ) -> Message | None:
        row = self._session.execute(
            select(Message, (Message.content_json == content).label("same_content"))
            .where(Message.conversation_id == conversation_id, Message.client_message_key == key)
        ).one_or_none()
        if row is None:
            return None
        if row.Message.role != "customer" or not row.same_content or row.Message.reply_to_message_id != reply_to_id:
            raise MessageConflict("Client message key already used for a different message")
        return row.Message
