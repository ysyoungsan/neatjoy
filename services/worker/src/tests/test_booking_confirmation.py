"""Review, confirmation and retries through the same service used by Flask."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier

import pytest
from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from backend_core.config import MessagingConfig
from backend_core.db.models import Conversation, CustomerProperty, Job, Property, Ticket
from backend_core.repositories.conversation import BookingRevisionConflict, ConversationClosed, ConversationRepository
from backend_core.repositories.ticket import InactiveTicketType
from backend_core.schemas.booking import BookingRequest
from backend_core.schemas.conversation import BookingConfirmation
from backend_core.services.booking_service import BookingUnavailable
from backend_core.services.conversation_service import ConversationService

from .disposable_postgres import DISPOSABLE_QUEUE_TESTS
from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_booking_draft import draft_data
from .test_booking_rules import _prepare_quote
from .test_booking_workflow import _publish
from .test_conversation_repositories import _customer, _saved_property
from .test_pricing_rules import pricing_data
from .test_service_rules import catalogue
from .test_ticket import _configure, _execution_messages


pytestmark = DISPOSABLE_QUEUE_TESTS


def _prepare(sessions, rules, draft):
    customer = _customer(sessions)
    with sessions() as session, session.begin():
        repo = ConversationRepository(session, customer_id=customer)
        chat = repo.create()
        link = _saved_property(session, customer)
        repo.replace_booking(chat, draft=draft, customer_property_id=link.id)
        _publish(session, rules)
        _, ticket = _configure(session, count=1, workflow=_prepare_quote())
        return chat.id, customer, ticket["ticket_type_key"]


def _confirmation(review):
    return BookingConfirmation(booking_revision=review.booking_revision, review_key=review.review_key)


def test_review_is_read_only_and_confirmation_pins_the_review_once(sessions, booking_configuration, draft_data):
    chat, customer, key = _prepare(sessions, booking_configuration, draft_data)
    service = ConversationService(sessions)
    review = service.review_booking(chat, customer_id=customer)
    assert review.booking_revision == 1 and review.owner_review_required
    assert review.property.street_address == "1 Test St" and review.bathroom_count == 2
    assert review.service_name == "Bathroom Cleaning" and review.frequency_name == "One-off"
    assert review.answer_labels == {"screen": "Screen", "access": "Access", "buildup": "Buildup"}
    assert review.assessment.model_dump() == draft_data["assessment"]
    assert review.access_notes == "Side gate" and review.preferred_date.isoformat() == "2028-02-29"
    assert "configuration" not in review.model_dump() and "pricing_plan" not in review.model_dump_json()
    confirm = partial(service.confirm_booking, chat, customer_id=customer, confirmation=_confirmation(review))
    with pytest.raises(InactiveTicketType):
        confirm(ticket_type_key="inactive")
    assert service.review_booking(chat, customer_id=customer) == review
    with sessions() as session:
        assert session.scalar(select(Ticket.id).where(Ticket.origin_conversation_id == chat)) is None

    receipt = confirm(ticket_type_key=key)
    with sessions() as session, session.begin():
        ticket = session.get(Ticket, receipt.ticket_id)
        assert ticket.origin_conversation_id == chat
        assert ticket.customer_property_id == review.property.customer_property_id
        request = BookingRequest.model_validate(ticket.request_json)
        assert request.assessment == review.assessment and request.access_notes == review.access_notes
        assert session.scalar(select(Job.id).where(Job.ticket_id == ticket.id)) is None
        conversation = session.get(Conversation, chat)
        assert conversation.status == "open" and conversation.booking_revision == 2
        assert conversation.booking_draft is conversation.selected_customer_property_id is None
        revised = _publish(session, booking_configuration, version=2)
        assert request.configuration.model_dump() != revised.item_ids
        ConversationRepository.replace_booking(conversation, draft={"bathroom_count": 3}, customer_property_id=None)

    assert confirm(ticket_type_key=key) == receipt
    with pytest.raises(BookingRevisionConflict):
        confirm(ticket_type_key=key, confirmation=BookingConfirmation(booking_revision=1, review_key="0" * 64))
    with sessions() as session:
        assert session.get(Conversation, chat).booking_draft == {"bathroom_count": 3}
    service.close_conversation(chat, customer_id=customer)
    assert confirm(ticket_type_key=key) == receipt
    with pytest.raises(ConversationClosed):
        service.review_booking(chat, customer_id=customer)
    with pytest.raises(PermissionError):
        confirm(ticket_type_key=key, customer_id=_customer(sessions))


def test_failed_publication_preserves_the_review_and_draft(sessions, booking_configuration, draft_data):
    chat, customer, key = _prepare(sessions, booking_configuration, draft_data)
    service = ConversationService(sessions, messaging=MessagingConfig(execution_queue="missing_queue"))
    review = service.review_booking(chat, customer_id=customer)
    with pytest.raises(ProgrammingError):
        service.confirm_booking(chat, customer_id=customer, confirmation=_confirmation(review), ticket_type_key=key)
    assert service.review_booking(chat, customer_id=customer) == review
    with sessions() as session:
        assert session.scalar(select(Ticket.id).where(Ticket.origin_conversation_id == chat)) is None


def test_new_rules_or_property_switch_require_fresh_review(sessions, booking_configuration, draft_data):
    draft_data["assessment"]["bathrooms"][0]["answers"]["buildup"] = "light"
    chat, customer, key = _prepare(sessions, booking_configuration, draft_data)
    service = ConversationService(sessions)
    with pytest.raises(PermissionError):
        service.review_booking(chat, customer_id=_customer(sessions))
    initial = service.review_booking(chat, customer_id=customer)
    assert not initial.owner_review_required
    with sessions() as session, session.begin():
        second = _saved_property(session, customer, "2 Test St").id
        booking_configuration["pricing_rules"]["plans"][0]["bathroom_pricing"]["hourly_rate_minor"] = 13000
        _publish(session, booking_configuration, version=2)
    updated = service.review_booking(chat, customer_id=customer)
    assert updated.booking_revision == initial.booking_revision and updated.review_key != initial.review_key
    confirm = partial(service.confirm_booking, chat, customer_id=customer, ticket_type_key=key)
    with pytest.raises(BookingRevisionConflict):
        confirm(confirmation=_confirmation(initial))
    with sessions() as session, session.begin():
        link = session.get(CustomerProperty, updated.property.customer_property_id)
        session.get(Property, link.property_id).street_address = "3 Test St"
    with pytest.raises(BookingRevisionConflict):
        confirm(confirmation=_confirmation(updated))
    corrected = service.review_booking(chat, customer_id=customer)
    assert corrected.property.street_address == "3 Test St" and corrected.booking_revision == 1
    service.select_property(chat, customer_id=customer, customer_property_id=second, booking_revision=1)
    with pytest.raises(BookingRevisionConflict):
        confirm(confirmation=_confirmation(corrected))
    with pytest.raises(BookingRevisionConflict):
        service.review_booking(chat, customer_id=customer)
    with sessions() as session:
        assert session.scalar(select(Ticket.id).where(Ticket.origin_conversation_id == chat)) is None


def test_review_requires_a_complete_supported_booking_and_active_rules(sessions, booking_configuration, draft_data):
    customer = _customer(sessions)
    service = ConversationService(sessions)
    chat = service.create_conversation(customer_id=customer)
    with pytest.raises(BookingRevisionConflict):
        service.review_booking(chat.id, customer_id=customer)
    with sessions() as session, session.begin():
        row = session.get(Conversation, chat.id)
        link = _saved_property(session, customer, postcode="2001")
        ConversationRepository.replace_booking(row, draft=draft_data, customer_property_id=link.id)
    with pytest.raises(BookingUnavailable):
        service.review_booking(chat.id, customer_id=customer)
    with sessions() as session, session.begin():
        _publish(session, booking_configuration)
    with pytest.raises(BookingRevisionConflict):
        service.review_booking(chat.id, customer_id=customer)


def test_two_simultaneous_confirmations_create_one_ticket(fresh_postgres_engine, booking_configuration, draft_data):
    sessions = partial(Session, fresh_postgres_engine)
    chat, customer, key = _prepare(sessions, booking_configuration, draft_data)
    service = ConversationService(sessions)
    confirmation = _confirmation(service.review_booking(chat, customer_id=customer))
    ready = Barrier(2, timeout=10)

    def submit():
        ready.wait()
        return service.confirm_booking(chat, customer_id=customer, confirmation=confirmation, ticket_type_key=key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        one, two = pool.submit(submit), pool.submit(submit)
    assert one.result() == two.result()
    with sessions() as session:
        assert session.scalars(select(Ticket.id)).all() == [one.result().ticket_id]
        assert len(_execution_messages(session, one.result().ticket_id)) == 1
        assert session.get(Conversation, chat).booking_revision == 2
