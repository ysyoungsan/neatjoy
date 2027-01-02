"""Accept a confirmed booking in the caller's Ticket transaction."""

from hashlib import sha256
import json
from uuid import UUID

from sqlalchemy.orm import Session

from backend_core.config import DEFAULT_MESSAGING, MessagingConfig
from backend_core.db.models import Conversation, Ticket
from backend_core.repositories.context_item import ContextItemRepository
from backend_core.repositories.conversation import BookingRevisionConflict, ConversationClosed, ConversationRepository
from backend_core.repositories.customer import CustomerRepository
from backend_core.repositories.ticket import TicketRepository
from backend_core.schemas.booking import BookingDraft, BookingPreferences, BookingRequest
from backend_core.schemas.conversation import BookingConfirmation, BookingReceipt, BookingReview, PropertyOption
from backend_core.services.ticket_service import TicketService


class BookingUnavailable(LookupError):
    """The booking rules are not available for new requests."""


class BookingService:
    def __init__(self, session: Session, *, messaging: MessagingConfig = DEFAULT_MESSAGING):
        self._session = session
        self._messaging = messaging

    def review_conversation(self, conversation_id: UUID, *, customer_id: UUID) -> BookingReview:
        chat = ConversationRepository(self._session, customer_id=customer_id).get_booking(conversation_id)
        review, _ = self._review(chat)
        return review

    def confirm_conversation(
        self, conversation_id: UUID, *, customer_id: UUID, confirmation: BookingConfirmation, ticket_type_key: str,
    ) -> BookingReceipt:
        """Serialise confirmation with draft edits and reuse the receipt after a lost response."""
        conversations = ConversationRepository(self._session, customer_id=customer_id)
        chat = conversations.get(conversation_id, for_update=True)
        request_key = f"booking:{chat.id}:{confirmation.booking_revision}:{confirmation.review_key}"
        if chat.booking_revision != confirmation.booking_revision:
            existing = TicketRepository(self._session).confirmed_booking_id(
                request_key, conversation_id=chat.id, customer_id=customer_id,
            )
            if existing is not None:
                return BookingReceipt(ticket_id=existing)
            raise BookingRevisionConflict("Booking changed since review")
        if chat.status != "open":
            raise ConversationClosed("Conversation is closed")

        review, request = self._review(chat, for_update=True)
        if confirmation.review_key != review.review_key:
            raise BookingRevisionConflict("Booking details or rules changed since review")
        ticket = self._create_ticket(
            request, customer_property_id=review.property.customer_property_id, ticket_type_key=ticket_type_key,
            request_key=request_key, origin_conversation_id=chat.id,
        )
        conversations.replace_booking(chat, draft=None, customer_property_id=None)
        return BookingReceipt(ticket_id=ticket.id)

    @staticmethod
    def _review_key(chat: Conversation, address: PropertyOption, request: BookingRequest) -> str:
        # A review changes on publication or address correction even if the draft revision stays the same.
        snapshot = [str(chat.id), chat.booking_revision, address.model_dump(mode="json"), request.model_dump(mode="json")]
        return sha256(json.dumps(snapshot, sort_keys=True).encode("utf-8")).hexdigest()

    def _review(self, chat: Conversation, *, for_update: bool = False) -> tuple[BookingReview, BookingRequest]:
        if not chat.booking_draft or chat.selected_customer_property_id is None:
            raise BookingRevisionConflict("A draft and selected property are required")
        address = CustomerRepository(self._session).get_property(
            chat.customer_id, chat.selected_customer_property_id, for_update=for_update,
        )
        try:
            configuration = ContextItemRepository(self._session).get_booking_rules()
        except (LookupError, ValueError) as error:
            raise BookingUnavailable("Booking rules unavailable") from error
        try:
            request = BookingRequest.from_draft(BookingDraft.model_validate(chat.booking_draft), configuration)
            outcome = configuration.assess_request(
                request, country_code=address.country_code, postcode=address.postcode,
            )
        except ValueError as error:
            raise BookingRevisionConflict("Booking needs correction") from error
        if outcome == "unsupported_service":
            raise BookingRevisionConflict("Unsupported booking")

        rules = configuration.rules
        service = rules.service_rules.get_service(request.service)
        frequency = next(item for item in rules.service_rules.frequencies if item.key == request.frequency)
        factors = rules.assessment_rules.factors_for(service.assessment_profile)
        answered = set(request.assessment.booking)
        for room in request.assessment.bathrooms:
            answered.update(room.answers)
        review = BookingReview(
            booking_revision=chat.booking_revision, review_key=self._review_key(chat, address, request),
            property=address, service_name=service.name, frequency_name=frequency.name,
            bathroom_count=request.bathroom_count, assessment=request.assessment,
            answer_labels={key: factor.label for key, factor in factors.items() if key in answered},
            owner_review_required=outcome == "owner_review_required",
            **request.model_dump(mode="json", include=set(BookingPreferences.model_fields)),
        )
        return review, request

    def confirm_booking(
        self, *, customer_id: UUID, customer_property_id: UUID, draft: BookingDraft,
        ticket_type_key: str, request_key: str,
    ) -> Ticket:
        """Use the authenticated customer and backend-selected Ticket type and request key."""
        CustomerRepository(self._session).lock_customer_property(customer_id, customer_property_id)
        # A retry after publication must still compare against the original confirmed request.
        original = TicketRepository(self._session).request_data(request_key, customer_property_id=customer_property_id)
        item_ids = None if original is None else BookingRequest.model_validate(original).configuration.model_dump()
        configuration = ContextItemRepository(self._session).get_booking_rules(item_ids)
        request = BookingRequest.from_draft(draft, configuration)
        return self._create_ticket(
            request, customer_property_id=customer_property_id, ticket_type_key=ticket_type_key, request_key=request_key,
        )

    def _create_ticket(
        self, request: BookingRequest, *, customer_property_id: UUID, ticket_type_key: str,
        request_key: str, origin_conversation_id: UUID | None = None,
    ) -> Ticket:
        return TicketService(self._session, messaging=self._messaging).create_ticket(
            ticket_type_key=ticket_type_key, request_key=request_key, customer_property_id=customer_property_id,
            request_json=request.model_dump(mode="json"), origin_conversation_id=origin_conversation_id,
        )
