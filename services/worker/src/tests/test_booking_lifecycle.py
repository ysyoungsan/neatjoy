"""Committed booking lifecycle through the default Worker and real approval services."""

import os
from dataclasses import replace
from functools import partial
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend_core.db.models import Approval, BusinessOwner, Quote
from backend_core.repositories.business_owner import BusinessOwnerRepository
from backend_core.schemas.state import StateData
from backend_core.services.approval_service import ApprovalService
from backend_core.services.booking_service import BookingService

from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_booking_draft import draft_data
from .test_booking_workflow import _prepare
from .test_pricing_rules import pricing_data
from .test_service_rules import catalogue
from .test_worker_integration import _rows, build


pytestmark = pytest.mark.skipif(
    os.getenv("NEATJOY_RUN_CONCURRENCY_TESTS") != "1", reason="Requires disposable PostgreSQL",
)


@pytest.fixture
def postgres_engine(fresh_postgres_engine):
    """Isolate the default Worker registry and active rules from other committed tests."""
    return fresh_postgres_engine


def _confirm(engine, rules, draft, buildup):
    draft["assessment"]["bathrooms"][0]["answers"]["buildup"] = buildup
    with Session(engine) as session, session.begin():
        case, args, _ = _prepare(session, rules, draft)
        ticket = BookingService(session).confirm_booking(**args)
        case = replace(case, ticket_id=ticket.id)
    assert not _rows(engine, case)["states"]
    return case, args


def _owner_decision(engine, owner_admin, case, decision):
    owner_id = uuid4()
    with owner_admin.begin():
        owner_admin.add(BusinessOwner(id=owner_id, auth_user_id=uuid4(), is_active=True))
    with Session(engine) as session:
        assert session.scalar(select(Quote).where(Quote.ticket_id == case.ticket_id)) is None
        review = session.scalars(select(Approval).where(Approval.ticket_id == case.ticket_id)).one()
        assert (review.decision_maker, review.decision, review.target_id) == ("owner", "pending", case.ticket_id)
        approval_id = review.id
    ApprovalService(partial(Session, engine)).record_owner_decision(
        ticket_id=case.ticket_id, approval_id=approval_id, owner_id=owner_id,
        verify_owner=BusinessOwnerRepository.can_review_ticket, decision=decision,
    )


def _customer_offer(engine, case):
    with Session(engine) as session:
        offer = session.execute(
            select(Quote, Approval)
            .join_from(Quote, Approval, Approval.ticket_id == Quote.ticket_id)
            .where(Quote.ticket_id == case.ticket_id, Approval.decision_maker == "customer")
        ).one()
        assert offer.Approval.target_id == offer.Quote.id
        return offer


def _assert_closed_once(engine, build, case, reason):
    rows = _rows(engine, case)
    history = rows["states"]
    assert [row["version"] for row in history] == list(range(1, len(history) + 1))
    StateData.model_validate(history[0]["data"]).require_initial()
    assert all(row["data"]["ticket"]["status"] == "in_progress" for row in history[1:-1])
    final = StateData.model_validate(history[-1]["data"])
    assert (final.ticket.status, final.ticket.closure_reason) == ("closed", reason)
    job, = final.jobs
    assert job.status == "completed"
    assert len(rows["job_outputs"]) == len(final.outputs)
    attempts = sorted(rows["job_attempts"], key=lambda item: item["attempt_no"])
    waits = sum(run["status"] == "yielded" for run in rows["step_runs"])
    assert [item["status"] for item in attempts] == ["yielded"] * waits + ["completed"]
    assert all(item["ended_at"] is not None for item in attempts)
    assert build().poll_once()
    assert _rows(engine, case) == rows


@pytest.mark.parametrize("buildup, decision, price, quote_status, reason", [
    ("light", "approved", 10400, "accepted", "completed"),
    ("light", "declined", 10400, "declined", "declined"),
    ("heavy", "approved", 12800, "accepted", "completed"),
])
def test_customer_decision_closes_booking_once(
    postgres_engine, build, owner_admin, booking_configuration, draft_data, buildup, decision, price, quote_status, reason,
):
    case, args = _confirm(postgres_engine, booking_configuration, draft_data, buildup)
    assert build().poll_once()
    if buildup == "heavy":
        _owner_decision(postgres_engine, owner_admin, case, "approved")
        assert build().poll_once()

    waiting = _rows(postgres_engine, case)
    state = StateData.model_validate(waiting["states"][-1]["data"])
    assert state.ticket.status == "in_progress" and state.jobs[0].status == "waiting"
    assert build().poll_once()
    assert _rows(postgres_engine, case) == waiting

    offer = _customer_offer(postgres_engine, case)
    assert (offer.Quote.status, offer.Quote.total_minor, offer.Quote.currency) == ("offered", price, "AUD")
    assert offer.Approval.decision == "pending"
    target = dict(ticket_id=case.ticket_id, approval_id=offer.Approval.id, quote_id=offer.Quote.id,
                  customer_id=args["customer_id"], decision=decision)
    approvals = ApprovalService(partial(Session, postgres_engine))
    result = approvals.record_quote_decision(**target)
    assert approvals.record_quote_decision(**target) == result
    assert _rows(postgres_engine, case) == waiting
    assert build().poll_once()

    # A replay after closure must reuse the exact Ticket, offer and decision.
    with Session(postgres_engine) as session, session.begin():
        assert BookingService(session).confirm_booking(**args).id == case.ticket_id
    assert approvals.record_quote_decision(**target) == result
    _assert_closed_once(postgres_engine, build, case, reason)
    saved = _customer_offer(postgres_engine, case)
    assert (saved.Quote.id, saved.Quote.status, saved.Quote.total_minor) == (offer.Quote.id, quote_status, price)
    assert (saved.Approval.id, saved.Approval.decision) == (offer.Approval.id, decision)


@pytest.mark.parametrize("buildup, decision", [("heavy", "declined"), ("unsure", "approved")])
def test_owner_decision_without_a_quote_only_closes_on_decline(
    postgres_engine, build, owner_admin, booking_configuration, draft_data, buildup, decision,
):
    case, _ = _confirm(postgres_engine, booking_configuration, draft_data, buildup)
    assert build().poll_once()
    _owner_decision(postgres_engine, owner_admin, case, decision)
    if decision == "declined":
        assert build().poll_once()
        _assert_closed_once(postgres_engine, build, case, "declined")
    else:
        # The configured review answer has no rate. Approval cannot supply one.
        assert not build().poll_once()
        rows = _rows(postgres_engine, case)
        state = StateData.model_validate(rows["states"][-1]["data"])
        assert state.ticket.status == "in_progress" and state.jobs[0].status == "failed"
        assert build().poll_once()
        assert _rows(postgres_engine, case) == rows
    with Session(postgres_engine) as session:
        assert session.scalar(select(Quote).where(Quote.ticket_id == case.ticket_id)) is None
        review = session.scalars(select(Approval).where(Approval.ticket_id == case.ticket_id)).one()
        assert (review.decision_maker, review.decision) == ("owner", decision)
