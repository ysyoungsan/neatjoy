"""Customer-scoped property registration on disposable PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models import Conversation, CustomerProperty, Property
from backend_core.repositories.conversation import BookingRevisionConflict, ConversationClosed, ConversationRepository
from backend_core.repositories.customer import PropertyRegistrationConflict
from backend_core.schemas.property import PropertyRegistration
from backend_core.services.booking_draft_service import BookingDraftService
from backend_core.services.conversation_service import ConversationService

from .test_conversation_repositories import _customer, _guest, _saved_property


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1", reason="Requires disposable PostgreSQL",
)


@pytest.fixture
def address():
    return PropertyRegistration(
        street_address="  1   Test St  ", suburb=" Test ", region="NSW", postcode="2000", role="tenant",
    )


def test_first_registration_selects_once_and_later_addresses_leave_the_booking_alone(sessions, address):
    service = ConversationService(sessions)
    customer_id = _customer(sessions)
    chat = service.create_conversation(customer_id=customer_id)
    draft = {"bathroom_count": 2, "access_notes": "Original address"}
    with sessions() as session, session.begin():
        row = ConversationRepository(session, customer_id=customer_id).get_booking(chat.id, expected_revision=0)
        ConversationRepository.replace_booking(row, draft=draft, customer_property_id=None)

    def register(details, revision):
        return service.register_property(chat.id, customer_id=customer_id, details=details, booking_revision=revision)

    first = register(address, 1)
    assert first.customer_property_id == first.selected_customer_property_id
    assert first.booking_revision == 2
    with pytest.raises(BookingRevisionConflict):
        register(address, 1)
    retry = address.model_copy(update={"street_address": "1 TEST st", "suburb": "test", "region": "nsw"})
    assert register(retry, 2) == first
    second = register(address.model_copy(update={"street_address": "Unit 2, 1 Test St"}), 2)
    assert second.customer_property_id != first.customer_property_id
    assert second.selected_customer_property_id == first.customer_property_id
    assert second.booking_revision == 2
    options = service.list_properties(chat.id, customer_id=customer_id)
    assert [p.street_address for p in options.properties] == ["1 Test St", "Unit 2, 1 Test St"]
    with sessions() as session:
        row = session.get(Conversation, chat.id)
        assert row.booking_draft == draft and row.booking_revision == 2
        link = session.get(CustomerProperty, first.customer_property_id)
        assert link.customer_id == customer_id and link.role == "tenant"
        saved = session.get(Property, link.property_id)
        assert saved.country_code == "AU" and saved.timezone == "Australia/Sydney"
        assert saved.suburb == "Test" and saved.access_notes is None

    switched = service.select_property(
        chat.id, customer_id=customer_id, customer_property_id=second.customer_property_id, booking_revision=2,
    )
    assert switched.booking_revision == 3
    with sessions() as session:
        assert session.get(Conversation, chat.id).booking_draft is None


def test_same_address_never_grants_access_to_someone_elses_property(sessions, address):
    service = ConversationService(sessions)
    customer_id, other_id = _customer(sessions), _customer(sessions)
    with sessions() as session, session.begin():
        other = _saved_property(session, other_id)
        other_link, other_property = other.id, other.property_id
    chat = service.create_conversation(customer_id=customer_id)
    result = service.register_property(chat.id, customer_id=customer_id, details=address, booking_revision=0)
    assert result.customer_property_id != other_link
    with sessions() as session:
        link = session.get(CustomerProperty, result.customer_property_id)
        assert link.property_id != other_property
        assert session.get(Property, link.property_id).access_notes is None
        assert session.get(Property, other_property).access_notes == "Private"


def test_conflicting_relationship_or_ambiguous_address_does_not_change_the_booking(sessions, address):
    customer_id = _customer(sessions)
    service = ConversationService(sessions)
    chat = service.create_conversation(customer_id=customer_id)
    with sessions() as session, session.begin():
        original = _saved_property(session, customer_id, " 1  Test St ").id
    with pytest.raises(PropertyRegistrationConflict):
        service.register_property(
            chat.id, customer_id=customer_id, details=address.model_copy(update={"role": "owner"}), booking_revision=0,
        )
    with sessions() as session, session.begin():
        assert session.get(CustomerProperty, original).role == "tenant"
        _saved_property(session, customer_id)
    with pytest.raises(PropertyRegistrationConflict):
        service.register_property(chat.id, customer_id=customer_id, details=address, booking_revision=0)
    options = service.list_properties(chat.id, customer_id=customer_id)
    assert len(options.properties) == 2 and options.selected_customer_property_id is None
    assert options.booking_revision == 0


def test_registration_checks_the_open_customer_conversation_before_writing(sessions, address):
    service = ConversationService(sessions)
    customer_id, stranger = _customer(sessions), _customer(sessions)
    chat = service.create_conversation(customer_id=customer_id)
    guest_id = _guest(sessions).guest_session_id
    guest_chat = service.create_conversation(guest_session_id=guest_id)
    with sessions() as session, session.begin(), pytest.raises(PermissionError):
        guest = BookingDraftService(session, guest_session_id=guest_id)
        guest.register_property(guest_chat.id, details=address, expected_revision=0)
    for target, caller in [(uuid4(), customer_id), (guest_chat.id, customer_id), (chat.id, stranger)]:
        with pytest.raises(PermissionError):
            service.register_property(target, customer_id=caller, details=address, booking_revision=0)
    with pytest.raises(BookingRevisionConflict):
        service.register_property(chat.id, customer_id=customer_id, details=address, booking_revision=1)
    service.close_conversation(chat.id, customer_id=customer_id)
    with pytest.raises(ConversationClosed):
        service.register_property(chat.id, customer_id=customer_id, details=address, booking_revision=0)
    with sessions() as session:
        assert session.scalar(select(func.count()).select_from(Property)) == 0


def test_rollback_undoes_address_link_and_selection(sessions, address):
    customer_id = _customer(sessions)
    chat = ConversationService(sessions).create_conversation(customer_id=customer_id)
    with pytest.raises(RuntimeError, match="Rollback"), sessions() as session, session.begin():
        drafts = BookingDraftService(session, customer_id=customer_id)
        result = drafts.register_property(chat.id, details=address, expected_revision=0)
        property_id = session.get(CustomerProperty, result.customer_property_id).property_id
        raise RuntimeError("Rollback")
    with sessions() as session:
        assert session.get(Property, property_id) is None
        assert session.get(CustomerProperty, result.customer_property_id) is None
        row = session.get(Conversation, chat.id)
        assert row.selected_customer_property_id is None and row.booking_revision == 0


def test_concurrent_registration_across_conversations_creates_one_link(fresh_postgres_engine, address):
    sessions = partial(Session, fresh_postgres_engine)
    customer_id = _customer(sessions)
    service = ConversationService(sessions)
    chats = [service.create_conversation(customer_id=customer_id) for _ in range(2)]
    ready = Barrier(2, timeout=10)

    def register(chat):
        ready.wait()
        return service.register_property(chat.id, customer_id=customer_id, details=address, booking_revision=0)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(register, chats)
    assert first == second and first.booking_revision == 1
    assert first.selected_customer_property_id == first.customer_property_id
    with sessions() as session:
        assert session.scalar(select(func.count()).select_from(Property)) == 1
        assert session.scalar(select(func.count()).select_from(CustomerProperty)) == 1
