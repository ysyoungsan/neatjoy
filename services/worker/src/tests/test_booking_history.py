"""Customer-visible Ticket and Quote records on disposable PostgreSQL."""

import os
from uuid import uuid4

import pytest

from backend_core.db.models import CustomerProperty, Ticket
from backend_core.repositories.conversation import ConversationRepository
from backend_core.services.booking_history_service import BookingHistoryService
from backend_core.services.ticket_service import TicketService

from .test_conversation_repositories import _customer, _saved_property
from .test_job_attempt_integration import _claim, _snapshot
from .test_job_resumption import _quote
from .test_ticket import _accept, _configure, _initialise


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1", reason="Requires disposable PostgreSQL",
)


def test_status_uses_latest_state_without_initialising_or_exposing_internal_data(db_session, sessions):
    customer = _customer(sessions)
    with db_session.begin():
        case, _ = _accept(db_session)
        link = _saved_property(db_session, customer)
        db_session.get(Ticket, case.ticket_id).customer_property_id = link.id
    service = BookingHistoryService(sessions)
    submitted = service.ticket_status(case.ticket_id, customer_id=customer)
    assert submitted.status == "submitted" and submitted.submitted_at == submitted.updated_at
    assert not _snapshot(db_session, case)["states"]
    with db_session.begin():
        case = _initialise(db_session, case)
    assert service.ticket_status(case.ticket_id, customer_id=customer).status == "open"

    with db_session.begin():
        _claim(db_session, case)
        db_session.get(Ticket, case.ticket_id).execution_block = {"reason": "private diagnostic"}
    before = _snapshot(db_session, case)
    progress = service.ticket_status(case.ticket_id, customer_id=customer)
    assert progress.status == "in_progress" and progress.closure_reason is None
    assert progress.property == submitted.property
    assert "private" not in progress.model_dump_json().lower()
    assert _snapshot(db_session, case) == before


def test_history_is_scoped_to_the_exact_property_link_even_for_shared_addresses(db_session, sessions):
    customer, other = _customer(sessions), _customer(sessions)
    with db_session.begin():
        link = _saved_property(db_session, customer)
        db_session.add(CustomerProperty(customer_id=other, property_id=link.property_id, role="owner"))
        case, _ = _accept(db_session)
        db_session.get(Ticket, case.ticket_id).customer_property_id = link.id
        _quote(db_session, case).status = "accepted"
        internal, _ = _accept(db_session)
        _quote(db_session, internal).status = "declined"

    service = BookingHistoryService(sessions)
    for actor, ticket_id in ((other, case.ticket_id), (customer, internal.ticket_id), (customer, uuid4())):
        with pytest.raises(PermissionError):
            service.ticket_status(ticket_id, customer_id=actor)
        assert service.quote_history(customer_id=actor, ticket_id=ticket_id, limit=10, offset=0).quotes == []
    assert service.booking_statuses(
        customer_id=other, ticket_type_key=case.initial_state.ticket.type, conversation_id=None, limit=10, offset=0,
    ) == ([], None)
    assert service.quote_history(customer_id=other, limit=10, offset=0).quotes == []
    only, = service.quote_history(customer_id=customer, limit=10, offset=0).quotes
    assert only.ticket_id == case.ticket_id


def test_booking_statuses_can_follow_one_conversation_or_page_the_customer_account(db_session, sessions):
    customer = _customer(sessions)
    with db_session.begin():
        link = _saved_property(db_session, customer)
        chats = ConversationRepository(db_session, customer_id=customer)
        chat_id = chats.create().id
        case, request = _configure(db_session)
        tickets = TicketService(db_session)
        first_id = tickets.create_ticket(
            **request, customer_property_id=link.id, origin_conversation_id=chat_id,
        ).id
        second_id = tickets.create_ticket(
            **(request | {"request_key": f"next:{case.suffix}"}),
            customer_property_id=link.id, origin_conversation_id=chats.create().id,
        ).id
        unrelated, _ = _accept(db_session)
        db_session.get(Ticket, unrelated.ticket_id).customer_property_id = link.id

    service = BookingHistoryService(sessions)
    search = dict(customer_id=customer, ticket_type_key=request["ticket_type_key"], limit=1)
    here, after = service.booking_statuses(**search, conversation_id=chat_id, offset=0)
    assert here == [service.ticket_status(first_id, customer_id=customer)] and after is None
    assert service.booking_statuses(**search, conversation_id=uuid4(), offset=0) == ([], None)
    first, after = service.booking_statuses(**search, conversation_id=None, offset=0)
    assert after == 1
    last, after = service.booking_statuses(**search, conversation_id=None, offset=after)
    assert after is None
    assert {item.ticket_id for item in first + last} == {first_id, second_id}
    assert (first[0].submitted_at, first[0].ticket_id) > (last[0].submitted_at, last[0].ticket_id)


def test_history_pages_issued_revisions_and_hides_drafts_and_unknown_statuses(db_session, sessions):
    customer = _customer(sessions)
    with db_session.begin():
        link = _saved_property(db_session, customer)
        case, _ = _accept(db_session)
        db_session.get(Ticket, case.ticket_id).customer_property_id = link.id
        for revision, status in enumerate(("superseded", "expired", "declined", "offered", "draft", "internal"), 1):
            quote = _quote(db_session, case, revision)
            quote.status = status
            quote.terms_json = {"revision": revision}
            quote.total_minor = revision * 1000

    service = BookingHistoryService(sessions)
    first = service.quote_history(customer_id=customer, ticket_id=case.ticket_id, limit=2, offset=0)
    assert first.next_offset == 2
    last = service.quote_history(customer_id=customer, limit=2, offset=first.next_offset)
    assert last.next_offset is None
    items = first.quotes + last.quotes
    assert [item.status for item in items] == ["offered", "declined", "expired", "superseded"]
    for revision, item in enumerate(reversed(items), 1):
        assert item.revision == revision and item.total_minor == revision * 1000
        assert item.terms == {"revision": revision} and item.decision is None
        assert "access_notes" not in item.model_dump_json()
