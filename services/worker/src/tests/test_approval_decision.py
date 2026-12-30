"""Authorised booking decisions on migrated disposable PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import partial
from threading import Barrier
from unittest.mock import ANY, Mock
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models import Approval, BusinessOwner, Quote, Ticket
from backend_core.repositories.approval import ApprovalConflict, ApprovalNotFound
from backend_core.repositories.business_owner import BusinessOwnerRepository
from backend_core.services.approval_service import ApprovalResult, ApprovalService

from .test_booking_request import booking_request
from .test_input_registration import readers
from .test_job_attempt_integration import _snapshot
from .test_job_resumption import _quote
from .test_request_quote_approval import _decision_args, _wait_for_approval


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1",
    reason="Booking policy tests require disposable PostgreSQL",
)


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
    with db_session.begin():
        row = db_session.get(Approval, response.id)
        decided_at = row.decided_at
        assert row.requested_at <= decided_at <= db_session.scalar(select(func.clock_timestamp()))
        if role == "customer":
            assert db_session.get(Quote, args["quote_id"]).status == "offered"
        else:
            args["verify_owner"].assert_called_once_with(ANY, args["owner_id"], case.ticket_id)

    assert record(**args, decision="approved") == response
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


def test_owner_must_still_be_active_when_recording_or_replaying(fresh_postgres_engine, owner_admin, booking_request):
    sessions = partial(Session, fresh_postgres_engine)
    with sessions() as session:
        _, record, args = _pending(session, sessions, booking_request, "owner")
    args["verify_owner"] = BusinessOwnerRepository.can_review_ticket
    with pytest.raises(PermissionError):
        record(**args, decision="approved")

    with owner_admin.begin():
        owner = BusinessOwner(id=args["owner_id"], auth_user_id=uuid4(), is_active=True)
        owner_admin.add(owner)
    assert record(**args, decision="approved") == ApprovalResult(args["approval_id"], "approved")
    with owner_admin.begin():
        owner.is_active = False
    with pytest.raises(PermissionError):
        record(**args, decision="approved")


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
    ("customer", "new_revision"), ("customer", "blocked"),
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
    with sessions() as session:
        saved = session.get(Approval, args["approval_id"])
        assert saved.decided_at is not None
        assert ApprovalResult(saved.id, saved.decision) in results
