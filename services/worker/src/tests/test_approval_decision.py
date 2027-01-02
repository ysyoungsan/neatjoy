"""Authorised booking decisions on migrated disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import partial
from threading import Barrier
from unittest.mock import ANY, Mock
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from backend_core.config import MessagingConfig
from backend_core.db.models import Approval, BusinessOwner, JobOutput, Quote, Ticket
from backend_core.repositories.approval import ApprovalConflict, ApprovalNotFound
from backend_core.repositories.business_owner import BusinessOwnerRepository
from backend_core.services.approval_service import ApprovalResult, ApprovalService

from .disposable_postgres import DISPOSABLE_QUEUE_TESTS
from .test_booking_request import booking_request
from .test_input_registration import readers
from .test_job_attempt_integration import _snapshot
from .test_job_resumption import _quote
from .test_request_quote_approval import _decision_args, _wait_for_approval
from .test_ticket import _execution_messages


pytestmark = DISPOSABLE_QUEUE_TESTS


def _pending(session, sessions, booking_request, role):
    if role == "owner":
        booking_request = booking_request | {"condition_flags": ["unsure"]}
    case, _ = _wait_for_approval(session, sessions, booking_request)
    service = ApprovalService(sessions)
    record = service.record_owner_decision if role == "owner" else service.record_quote_decision
    return case, record, _decision_args(session, case, role=role)


@pytest.mark.parametrize("role", ["owner", "customer"])
def test_only_the_first_decision_writes_and_retries_recheck_access(db_session, readers, booking_request, role):
    case, record, args = _pending(db_session, readers, booking_request, role)
    before = _snapshot(db_session, case)
    response = record(**args, decision="approved")
    assert response == ApprovalResult(args["approval_id"], "approved")
    assert response.new_decision
    with db_session.begin():
        row = db_session.get(Approval, response.id)
        decided_at = row.decided_at
        assert row.requested_at <= decided_at <= db_session.scalar(select(func.clock_timestamp()))
        if role == "customer":
            assert db_session.get(Quote, args["quote_id"]).status == "offered"
        else:
            args["verify_owner"].assert_called_once_with(ANY, args["owner_id"], case.ticket_id)

    replay = record(**args, decision="approved")
    assert replay == response and not replay.new_decision
    with pytest.raises(ApprovalConflict, match="different decision"):
        record(**args, decision="declined")
    if role == "owner":
        args["verify_owner"].return_value = False
    else:
        args["customer_id"] = uuid4()
    with pytest.raises(PermissionError):
        record(**args, decision="approved")
    assert _snapshot(db_session, case) == before
    with db_session.begin():
        row = db_session.get(Approval, response.id)
        assert (row.decision, row.decided_at) == ("approved", decided_at)
        assert _execution_messages(db_session, case.ticket_id) == [{
            "schema_version": 1, "message_type": "approval_decided",
            "ticket_id": str(case.ticket_id), "approval_id": str(response.id),
        }]


def test_failed_publication_keeps_the_approval_pending(db_session, readers, booking_request):
    case, _, args = _pending(db_session, readers, booking_request, "customer")
    service = ApprovalService(readers, messaging=MessagingConfig(execution_queue="missing_queue"))
    with pytest.raises(ProgrammingError):
        service.record_quote_decision(**args, decision="declined")
    with db_session.begin():
        approval = db_session.get(Approval, args["approval_id"])
        assert (approval.decision, approval.decided_at) == ("pending", None)
        assert _execution_messages(db_session, case.ticket_id) == []


@pytest.mark.parametrize("role", ["customer", "owner"])
def test_invalid_or_unauthorised_decision_leaves_request_pending(db_session, readers, booking_request, role):
    _, record, args = _pending(db_session, readers, booking_request, role)
    for decision in ("pending", "accepted", None, True):
        with pytest.raises(ValueError, match="approved or declined"):
            record(**args, decision=decision)
    with pytest.raises(ApprovalNotFound):
        record(**(args | {"approval_id": uuid4()}), decision="declined")
    with pytest.raises(PermissionError):
        record(**(args | {"ticket_id": uuid4()}), decision="approved")
    if role == "customer":
        with pytest.raises(ApprovalNotFound):
            record(**(args | {"quote_id": uuid4()}), decision="approved")
        args["customer_id"] = uuid4()
    else:
        args["verify_owner"].return_value = False
    with pytest.raises(PermissionError):
        record(**args, decision="declined")
    with db_session.begin():
        row = db_session.get(Approval, args["approval_id"])
        assert (row.decision, row.decided_at) == ("pending", None)
        assert _execution_messages(db_session, row.ticket_id) == []


def test_owner_must_still_be_active_when_recording_or_replaying(fresh_postgres_engine, owner_admin, booking_request):
    sessions = partial(Session, fresh_postgres_engine)
    with sessions() as session:
        _, record, args = _pending(session, sessions, booking_request, "owner")
    pending = partial(ApprovalService(sessions).pending_owner_reviews, owner_id=args["owner_id"], limit=5, offset=0)
    args["verify_owner"] = BusinessOwnerRepository.can_review_ticket
    assert pending().reviews == []
    with pytest.raises(PermissionError):
        record(**args, decision="approved")

    with owner_admin.begin():
        owner = BusinessOwner(id=args["owner_id"], auth_user_id=uuid4(), is_active=True)
        owner_admin.add(owner)
    review, = pending().reviews
    assert review.approval_id == args["approval_id"] and review.condition_flags == ["unsure"]
    assert "assessment" not in review.model_dump()
    with owner_admin.begin():
        owner.is_active = False
    assert pending().reviews == []
    with owner_admin.begin():
        owner.is_active = True
    assert record(**args, decision="approved") == ApprovalResult(args["approval_id"], "approved")
    assert pending().reviews == []
    with owner_admin.begin():
        owner.is_active = False
    with pytest.raises(PermissionError):
        record(**args, decision="approved")


def test_pending_quote_is_private_current_and_read_only(db_session, readers, booking_request):
    case, record, args = _pending(db_session, readers, booking_request, "customer")
    before = _snapshot(db_session, case)
    pending = partial(ApprovalService(readers).pending_quotes, customer_id=args["customer_id"], limit=1, offset=0)
    assert pending(customer_id=uuid4(), ticket_id=case.ticket_id).quotes == []
    assert pending(ticket_id=uuid4()).quotes == []
    assert pending(offset=1).quotes == []
    page = pending()
    assert page == pending(ticket_id=case.ticket_id) and page.next_offset is None
    offer, = page.quotes
    assert (offer.ticket_id, offer.approval_id, offer.quote_id) == (case.ticket_id, args["approval_id"], args["quote_id"])
    with db_session.begin():
        quote = db_session.get(Quote, args["quote_id"])
        assert (offer.scope, offer.terms, offer.total_minor) == (quote.scope_json, quote.terms_json, quote.total_minor)
    assert _snapshot(db_session, case) == before
    record(**args, decision="approved")
    assert pending().quotes == []


def test_business_owner_cannot_accept_a_customers_offer(db_session, readers, booking_request):
    case, _, args = _pending(db_session, readers, booking_request, "customer")
    with pytest.raises(ApprovalNotFound):
        ApprovalService(readers).record_owner_decision(
            ticket_id=case.ticket_id, approval_id=args["approval_id"], owner_id=uuid4(),
            verify_owner=Mock(return_value=True), decision="approved",
        )
    with db_session.begin():
        assert db_session.get(Approval, args["approval_id"]).decision == "pending"
        assert db_session.get(Quote, args["quote_id"]).status == "offered"


@pytest.mark.parametrize("role, change", [
    ("owner", "request"), ("owner", "link"), ("owner", "expired"),
    ("customer", "expired"), ("customer", "quote_expired"), ("customer", "superseded"),
    ("customer", "new_revision"), ("customer", "blocked"), ("customer", "future"), ("customer", "wrong_output"),
])
def test_stale_approval_cannot_be_decided(db_session, readers, booking_request, role, change):
    case, record, args = _pending(db_session, readers, booking_request, role)
    with db_session.begin():
        ticket = db_session.get(Ticket, case.ticket_id)
        if change == "request":
            ticket.request_json = booking_request
        elif change == "link":
            ticket.customer_property_id = None
        elif change == "blocked":
            ticket.execution_block = {"reason": "hold"}
        elif change == "future":
            approval = db_session.get(Approval, args["approval_id"])
            approval.requested_at = db_session.scalar(select(func.clock_timestamp())) + timedelta(hours=1)
        elif change == "wrong_output":
            output = db_session.scalars(select(JobOutput).where(
                JobOutput.job_id == case.job_id, JobOutput.key == "approval",
            )).one()
            output.value_json = {"entity": "Approval", "id": str(uuid4())}
        elif change == "expired":
            approval = db_session.get(Approval, args["approval_id"])
            now = db_session.scalar(select(func.clock_timestamp()))
            approval.requested_at = now - timedelta(minutes=1)
            approval.expires_at = now
        elif change == "quote_expired":
            db_session.get(Quote, args["quote_id"]).expires_at = db_session.scalar(select(func.clock_timestamp()))
        elif change == "superseded":
            db_session.get(Quote, args["quote_id"]).status = "superseded"
        else:
            _quote(db_session, case, revision=2)
    if role == "customer":
        page = ApprovalService(readers).pending_quotes(customer_id=args["customer_id"], limit=10, offset=0)
        assert page.quotes == []
    with pytest.raises(ApprovalConflict):
        record(**args, decision="approved")
    with db_session.begin():
        row = db_session.get(Approval, args["approval_id"])
        assert (row.decision, row.decided_at) == ("pending", None)


@pytest.mark.parametrize("role", ["customer", "owner"])
def test_concurrent_conflicting_decisions_have_one_winner(fresh_postgres_engine, booking_request, role):
    sessions = partial(Session, fresh_postgres_engine)
    with sessions() as session:
        _, record, args = _pending(session, sessions, booking_request, role)
    ready = Barrier(2, timeout=10)

    def submit(decision):
        ready.wait()
        try:
            return record(**args, decision=decision)
        except ApprovalConflict as error:
            assert "different decision" in str(error)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ("approved", "declined")))
    assert results.count(None) == 1
    assert sum(result.new_decision for result in results if result is not None) == 1
    with sessions() as session:
        saved = session.get(Approval, args["approval_id"])
        assert saved.decided_at is not None
        assert ApprovalResult(saved.id, saved.decision) in results
        message, = _execution_messages(session, saved.ticket_id)
        assert message["approval_id"] == str(saved.id)
