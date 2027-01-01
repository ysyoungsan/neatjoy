"""Conversation access for one verified customer or guest in the caller's transaction."""

from uuid import UUID

from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from backend_core.db.models import Conversation, Customer
from backend_core.repositories.guest_session import GuestSessionRepository


DEFAULT_PAGE_SIZE = 50


class BookingRevisionConflict(ValueError):
    """The caller must refresh the booking before applying another edit."""


class ConversationClosed(ValueError):
    """A closed conversation cannot accept booking changes."""


class ConversationRepository:
    """Supply the ID returned by require_customer() or require_guest()."""

    def __init__(
        self, session: Session, *, customer_id: UUID | None = None, guest_session_id: UUID | None = None,
    ):
        if (customer_id is None) == (guest_session_id is None):
            raise ValueError("Exactly one conversation owner is required")
        owner_id = customer_id if customer_id is not None else guest_session_id
        if not isinstance(owner_id, UUID):
            raise TypeError("Conversation owner ID must be a UUID")
        self._session = session
        self._owner_id = owner_id
        self._is_guest = guest_session_id is not None

    def _require_transaction(self) -> None:
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")

    def owner_filter(self, *, for_update: bool = False):
        """Apply the same ownership check to conversations and their messages."""
        if self._is_guest:
            active = GuestSessionRepository.active_id_query(self._owner_id, for_update=for_update)
            return Conversation.guest_session_id == active.scalar_subquery()
        return Conversation.customer_id == self._owner_id

    def create(self) -> Conversation:
        self._require_transaction()
        if self._is_guest:
            owner = Conversation.guest_session_id
            source = GuestSessionRepository.active_id_query(self._owner_id, for_update=True)
        else:
            owner = Conversation.customer_id
            source = select(Customer.id).where(Customer.id == self._owner_id)
        conversation = self._session.scalar(
            insert(Conversation).from_select([owner], source).returning(Conversation)
        )
        if conversation is None:
            raise PermissionError("Active conversation owner required")
        return conversation

    def get(self, conversation_id: UUID, *, for_update: bool = False) -> Conversation:
        query = select(Conversation).where(
            Conversation.id == conversation_id, self.owner_filter(for_update=for_update),
        ).execution_options(populate_existing=True)
        if for_update:
            self._require_transaction()
            query = query.with_for_update()
        conversation = self._session.scalar(query)
        if conversation is None:
            raise PermissionError("Conversation access required")
        return conversation

    def list_conversations(self, *, limit: int = DEFAULT_PAGE_SIZE, offset: int = 0) -> list[Conversation]:
        if type(limit) is not int or limit < 1 or type(offset) is not int or offset < 0:
            raise ValueError("Expected a positive limit and non-negative offset")
        return list(self._session.scalars(
            select(Conversation).where(self.owner_filter())
            .order_by(Conversation.created_at.desc(), Conversation.id.desc())
            .offset(offset).limit(limit).execution_options(populate_existing=True)
        ))

    def get_booking(self, conversation_id: UUID, *, expected_revision: int | None = None) -> Conversation:
        """Lock edits before checking the revision held by the caller."""
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise ValueError("Invalid booking revision")
        conversation = self.get(conversation_id, for_update=expected_revision is not None)
        if conversation.status != "open":
            raise ConversationClosed("Conversation is closed")
        if expected_revision is not None and conversation.booking_revision != expected_revision:
            raise BookingRevisionConflict("Booking revision mismatch")
        return conversation

    @staticmethod
    def replace_booking(
        conversation: Conversation, *, draft: dict | None, customer_property_id: UUID | None,
    ) -> None:
        """Apply one change to the locked conversation, even if both fields change."""
        if conversation.booking_draft != draft or conversation.selected_customer_property_id != customer_property_id:
            conversation.booking_draft = draft
            conversation.selected_customer_property_id = customer_property_id
            conversation.booking_revision += 1

    def discard_booking(self, conversation_id: UUID, *, expected_revision: int) -> int:
        if expected_revision is None:
            raise ValueError("Booking revision is required")
        conversation = self.get_booking(conversation_id, expected_revision=expected_revision)
        self.replace_booking(conversation, draft=None, customer_property_id=None)
        self._session.flush()
        return conversation.booking_revision

    def close(self, conversation_id: UUID) -> Conversation:
        conversation = self.get(conversation_id, for_update=True)
        if conversation.status == "open":
            self.replace_booking(conversation, draft=None, customer_property_id=None)
            conversation.status = "closed"
            self._session.flush()
        return conversation
