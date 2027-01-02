"""Conversation operations for a customer or guest verified by the caller."""

from collections.abc import Callable
from functools import partial
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.config import DEFAULT_MESSAGING, MessagingConfig
from backend_core.db.models import Conversation
from backend_core.repositories.conversation import DEFAULT_PAGE_SIZE, BookingRevisionConflict, ConversationRepository
from backend_core.repositories.customer import CustomerRepository
from backend_core.repositories.message import MessageRepository
from backend_core.schemas.booking_draft import BookingDraftUpdate
from backend_core.schemas.conversation import (
    BookingConfirmation,
    BookingReceipt,
    BookingReview,
    ConversationHistory,
    ConversationSummary,
    ConversationTurn,
    JoyReply,
    MessageResult,
    PendingTurn,
    PropertyOptions,
    PropertyRegistrationResult,
    PropertySelection,
)
from backend_core.schemas.property import PropertyRegistration
from backend_core.services.booking_draft_service import BookingContext, BookingDraftService
from backend_core.services.booking_service import BookingService


class ConversationService:
    """Use exactly one ID from require_customer() or require_guest() per operation."""

    def __init__(self, session_factory: Callable[[], Session], *, messaging: MessagingConfig = DEFAULT_MESSAGING):
        self._session_factory = session_factory
        self._messaging = messaging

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

    def list_properties(
        self, conversation_id: UUID, *, customer_id: UUID, limit: int = DEFAULT_PAGE_SIZE, offset: int = 0,
    ) -> PropertyOptions:
        with self._session_factory() as session, session.begin():
            chat = ConversationRepository(session, customer_id=customer_id).get_booking(conversation_id)
            return PropertyOptions(
                selected_customer_property_id=chat.selected_customer_property_id,
                booking_revision=chat.booking_revision,
                properties=CustomerRepository(session).list_properties(customer_id, limit=limit, offset=offset),
            )

    def register_property(
        self, conversation_id: UUID, *, customer_id: UUID, details: PropertyRegistration, booking_revision: int,
    ) -> PropertyRegistrationResult:
        with self._session_factory() as session, session.begin():
            return BookingDraftService(session, customer_id=customer_id).register_property(
                conversation_id, details=details, expected_revision=booking_revision,
            )

    def select_property(
        self, conversation_id: UUID, *, customer_id: UUID, customer_property_id: UUID, booking_revision: int,
    ) -> PropertySelection:
        with self._session_factory() as session, session.begin():
            return BookingDraftService(session, customer_id=customer_id).select_property(
                conversation_id, customer_property_id=customer_property_id, expected_revision=booking_revision,
            )

    def review_booking(self, conversation_id: UUID, *, customer_id: UUID) -> BookingReview:
        with self._session_factory() as session, session.begin():
            return BookingService(session).review_conversation(conversation_id, customer_id=customer_id)

    def confirm_booking(
        self, conversation_id: UUID, *, customer_id: UUID, confirmation: BookingConfirmation, ticket_type_key: str,
    ) -> BookingReceipt:
        with self._session_factory() as session, session.begin():
            return BookingService(session, messaging=self._messaging).confirm_conversation(
                conversation_id, customer_id=customer_id, confirmation=confirmation, ticket_type_key=ticket_type_key,
            )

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
                selected_customer_property_id=turn.conversation.selected_customer_property_id,
            )

    def get_booking_context(
        self, conversation_id: UUID, *, booking_revision: int,
        customer_id: UUID | None = None, guest_session_id: UUID | None = None,
    ) -> BookingContext:
        """Read once on the first booking tool call. Release the session before Joy continues."""
        with self._session_factory() as session, session.begin():
            drafts = BookingDraftService(session, customer_id=customer_id, guest_session_id=guest_session_id)
            return drafts.get_context(conversation_id, expected_revision=booking_revision)

    def save_assistant_reply(
        self, conversation_id: UUID, customer_message_id: UUID, *, reply: JoyReply,
        booking_update: BookingDraftUpdate | None = None, expected_booking_revision: int | None = None,
        customer_id: UUID | None = None, guest_session_id: UUID | None = None,
    ) -> ConversationTurn:
        """Commit the first reply and its staged changes together. Replays are read-only."""
        reply = JoyReply.model_validate(reply)
        with self._session_factory() as session, session.begin():
            messages = MessageRepository(session, customer_id=customer_id, guest_session_id=guest_session_id)
            build_content = partial(
                self._reply_content, reply=reply, update=booking_update, expected_revision=expected_booking_revision,
                drafts=BookingDraftService(session, customer_id=customer_id, guest_session_id=guest_session_id),
            )
            turn = messages.save_assistant_reply(
                conversation_id, customer_message_id, content_json=build_content,
            )
            return ConversationTurn(customer_message=turn.customer, assistant_message=turn.reply)

    def _reply_content(
        self, conversation: Conversation, *, reply: JoyReply, drafts: BookingDraftService,
        update: BookingDraftUpdate | None, expected_revision: int | None,
    ) -> dict:
        """Attach the actual revision after applying any edits in this same turn."""
        reply.validate_visitor(is_guest=conversation.customer_id is None)
        if reply.is_booking_action and expected_revision is None:
            raise ValueError("A booking action requires the original revision")
        if expected_revision is not None and expected_revision != conversation.booking_revision:
            raise BookingRevisionConflict("Booking revision mismatch")

        progress = drafts.update(conversation.id, update) if update is not None else None
        if reply.action == "review_booking":
            progress = progress or drafts.get_progress(conversation.id)
            if not progress.ready_for_confirmation:
                raise BookingRevisionConflict("Booking is not ready for review")

        content = self._text_content(reply.text)
        content["action"] = reply.action
        if reply.is_booking_action:
            content["booking_revision"] = conversation.booking_revision
        return content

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
