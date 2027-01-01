"""Ordered messages scoped to a verified conversation owner."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, get_args
from uuid import UUID

from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from backend_core.db.models import Conversation, Message
from backend_core.repositories.conversation import DEFAULT_PAGE_SIZE, ConversationRepository


MessageRole = Literal["customer", "assistant", "system"]


class MessageConflict(ValueError):
    """The message conflicts with the current conversation or an earlier submission."""


@dataclass(frozen=True)
class MessageTurn:
    """Rows under the conversation lock, valid only in the caller's transaction."""

    conversation: Conversation
    customer: Message
    reply: Message | None = None
    replayed: bool = False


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

    def list_recent_messages(self, conversation_id: UUID, *, limit: int = DEFAULT_PAGE_SIZE) -> list[Message]:
        """Limit in PostgreSQL, then put the visible messages back in conversation order."""
        if type(limit) is not int or limit < 1:
            raise ValueError("Expected a positive history limit")
        query = self._visible(conversation_id).order_by(Message.sequence_no.desc()).limit(limit)
        history = list(self._session.scalars(query))
        history.reverse()
        return history

    def get_assistant_reply(self, conversation_id: UUID, customer_message_id: UUID) -> Message | None:
        if not isinstance(customer_message_id, UUID):
            raise TypeError("Reply target must be a message ID")
        return self._session.scalar(
            self._visible(conversation_id).where(
                Message.role == "assistant", Message.reply_to_message_id == customer_message_id,
            ).order_by(Message.sequence_no).limit(1)
        )

    def start_turn(
        self, conversation_id: UUID, *, content_json: dict, client_message_key: str,
        reply_to_message_id: UUID | None = None,
    ) -> MessageTurn:
        """Return the original pair on retry. Only the latest question can be pending."""
        self._validate_submission(client_message_key, content_json, reply_to_message_id)
        conversation = self._conversations.get(conversation_id, for_update=True)
        existing = self._replay(conversation_id, client_message_key, content_json, reply_to_message_id)
        if existing is not None:
            reply = self.get_assistant_reply(conversation_id, existing.id)
            if reply is not None:
                return MessageTurn(conversation, existing, reply, replayed=True)

        self._require_open(conversation)
        latest = self._latest_visible(conversation_id)
        if existing is not None:
            if latest is None or latest.id != existing.id:
                raise MessageConflict("A newer message has superseded this turn")
            return MessageTurn(conversation, existing)
        if latest is not None and latest.role == "customer":
            raise MessageConflict("Retry the unanswered message before starting another turn")
        message = self._insert(conversation_id, "customer", content_json, client_message_key, reply_to_message_id)
        return MessageTurn(conversation, message)

    def save_assistant_reply(
        self, conversation_id: UUID, customer_message_id: UUID, *,
        content_json: dict | Callable[[Conversation], dict],
    ) -> MessageTurn:
        """Build new content under the conversation lock. A replay never calls the builder."""
        conversation = self._conversations.get(conversation_id, for_update=True)
        latest = self._latest_visible(conversation_id)
        if latest is not None and latest.id == customer_message_id and latest.role == "customer":
            self._require_open(conversation)
            if callable(content_json):
                content_json = content_json(conversation)
            if not isinstance(content_json, dict):
                raise ValueError("Invalid message content")
            reply = self._insert(conversation_id, "assistant", content_json, None, customer_message_id)
            return MessageTurn(conversation, latest, reply)

        # Another request may already have answered this question, even in an earlier turn.
        existing = self.get_assistant_reply(conversation_id, customer_message_id)
        if existing is not None:
            customer = self.get(conversation_id, customer_message_id)
            if customer is not None and customer.role == "customer":
                return MessageTurn(conversation, customer, existing, replayed=True)
        raise MessageConflict("Reply target must be the latest unanswered customer message")

    def _latest_visible(self, conversation_id: UUID) -> Message | None:
        recent = self.list_recent_messages(conversation_id, limit=1)
        return recent[0] if recent else None

    @staticmethod
    def _validate_submission(key: str, content: dict, reply_to_id: UUID | None) -> None:
        if not isinstance(content, dict):
            raise ValueError("Invalid message content")
        if (
            not isinstance(key, str) or not key.strip() or "\x00" in key
            or len(key) > Message.client_message_key.type.length
        ):
            raise ValueError("Invalid customer message key")
        if reply_to_id is not None and not isinstance(reply_to_id, UUID):
            raise TypeError("Reply target must be a message ID")

    @staticmethod
    def _require_open(conversation: Conversation) -> None:
        if conversation.status != "open":
            raise MessageConflict("Conversation is closed")

    def append(
        self, conversation_id: UUID, *, role: MessageRole, content_json: dict,
        client_message_key: str | None = None, reply_to_message_id: UUID | None = None,
    ) -> Message:
        """The backend chooses the role. The conversation lock serialises appends and closure."""
        if role not in get_args(MessageRole) or not isinstance(content_json, dict):
            raise ValueError("Invalid message role or content")
        if client_message_key is not None:
            if role != "customer":
                raise ValueError("Invalid customer message key")
            self._validate_submission(client_message_key, content_json, reply_to_message_id)
        if role == "assistant" and reply_to_message_id is not None:
            return self.save_assistant_reply(conversation_id, reply_to_message_id, content_json=content_json).reply

        conversation = self._conversations.get(conversation_id, for_update=True)
        if client_message_key is not None:
            existing = self._replay(conversation_id, client_message_key, content_json, reply_to_message_id)
            if existing is not None:
                return existing
        self._require_open(conversation)
        return self._insert(conversation_id, role, content_json, client_message_key, reply_to_message_id)

    def _insert(
        self, conversation_id: UUID, role: MessageRole, content_json: dict,
        client_message_key: str | None, reply_to_message_id: UUID | None,
    ) -> Message:
        if role != "assistant" and reply_to_message_id is not None:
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
