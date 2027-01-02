"""Committed booking lifecycle through the default Worker and real approval services."""

import json
import os
import subprocess
from dataclasses import replace
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from backend_core.config import MessagingConfig
from backend_core.db.models import Approval, BusinessOwner, Quote, Ticket
from backend_core.repositories.business_owner import BusinessOwnerRepository
from backend_core.repositories.pgmq import PgmqRepository
from backend_core.repositories.ticket_event import TicketEventRepository, TicketRecipient
from backend_core.schemas.queue_message import ApprovalRequest, TicketStatusChanged
from backend_core.schemas.state import StateData
from backend_core.services.approval_service import ApprovalService
from backend_core.services.booking_service import BookingService
from services.execution_queue import ExecutionQueue

from .disposable_postgres import DISPOSABLE_QUEUE_TESTS
from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_booking_draft import draft_data
from .test_booking_rules import _prepare_quote
from .test_booking_workflow import _prepare, _publish
from .test_input_registration import _customer_property
from .test_pricing_rules import pricing_data
from .test_service_rules import catalogue
from .test_ticket import _configure
from .test_worker_integration import _rows, build


pytestmark = DISPOSABLE_QUEUE_TESTS

customer_decisions = pytest.mark.parametrize("buildup, decision, price, quote_status, reason", [
    ("light", "approved", 10400, "accepted", "completed"),
    ("light", "declined", 10400, "declined", "declined"),
    ("heavy", "approved", 12800, "accepted", "completed"),
])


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


def _queued_events(engine, config):
    # Closing this session rolls back the read so Flask can still deliver the events.
    with Session(engine) as session:
        deliveries = PgmqRepository(session, config).read(config.events_queue)
    assert all(item.read_count == 1 for item in deliveries)
    return [item.message for item in sorted(deliveries, key=lambda item: item.message_id)]


def _pending_review(engine, owner_admin, case, auth_user_id):
    owner_id = uuid4()
    with owner_admin.begin():
        owner_admin.add(BusinessOwner(id=owner_id, auth_user_id=auth_user_id, is_active=True))
    with Session(engine) as session:
        assert session.scalar(select(Quote).where(Quote.ticket_id == case.ticket_id)) is None
        review = session.scalars(select(Approval).where(Approval.ticket_id == case.ticket_id)).one()
        assert (review.decision_maker, review.decision, review.target_id) == ("owner", "pending", case.ticket_id)
        return owner_id, review.id


def _owner_decision(engine, owner_admin, case, decision):
    owner_id, approval_id = _pending_review(engine, owner_admin, case, uuid4())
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


def _waiting_offer(engine, build, case, price):
    waiting = _rows(engine, case)
    state = StateData.model_validate(waiting["states"][-1]["data"])
    assert state.ticket.status == "in_progress" and state.jobs[0].status == "waiting"
    assert build().poll_once()
    assert _rows(engine, case) == waiting
    offer = _customer_offer(engine, case)
    assert (offer.Quote.status, offer.Quote.total_minor, offer.Quote.currency) == ("offered", price, "AUD")
    assert offer.Approval.decision == "pending"
    return waiting, offer


def _assert_final_offer(engine, case, offer, quote_status, decision):
    saved = _customer_offer(engine, case)
    assert (saved.Quote.id, saved.Quote.status, saved.Quote.total_minor) == (
        offer.Quote.id, quote_status, offer.Quote.total_minor,
    )
    assert (saved.Approval.id, saved.Approval.decision) == (offer.Approval.id, decision)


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


class BookingApi:
    """Run Flask in its own dependency environment against this test's temporary database."""

    def __init__(self, engine, ticket_type_key):
        self.customer = uuid4()
        self.owner = uuid4()
        self.root = Path(__file__).resolve().parents[3] / "api"
        exclude = ("SUPABASE_", "OPENAI_", "JOY_", "GUEST_SESSION_", "PGMQ_", "TICKET_", "LISTEN_", "API_EVENT_", "SSE_")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(exclude)}
        self.env.update(
            PYTHONPATH=os.pathsep.join([str(self.root), str(self.root.parents[1] / "packages")]),
            DATABASE_URL=engine.url.render_as_string(hide_password=False),
            BOOKING_TICKET_TYPE_KEY=ticket_type_key, OPENAI_API_KEY="offline-test", JOY_MODEL="test-model",
            JOY_TRACING_DISABLED="true", PYTHONIOENCODING="utf-8", SSE_HEARTBEAT_SECONDS="5",
        )

    def run(self, *, script="tests/booking_journey.py", **scenario):
        process = subprocess.run(
            [os.environ["NEATJOY_API_PYTHON"], "-B", script],
            cwd=self.root, env=self.env, capture_output=True, encoding="utf-8", timeout=60,
            input=json.dumps(dict(customer=str(self.customer), owner=str(self.owner), **scenario)),
        )
        assert process.returncode == 0, process.stderr
        return json.loads(process.stdout)

    def decide(self, booking, actor, decision, *, previous=None):
        return self.run(approval=dict(actor=actor, booking=booking, decision=decision, previous=previous))


@pytest.mark.skipif(not os.getenv("NEATJOY_API_PYTHON"), reason="Requires the Flask Python environment")
@pytest.mark.parametrize("queue_config", [
    MessagingConfig(),
    MessagingConfig(events_queue="booking_events", updated_channel="booking_updates", batch_size=2),
])
def test_flask_consumes_worker_events(
    postgres_engine, build, owner_admin, booking_configuration, draft_data, queue_config,
):
    case, args = _confirm(postgres_engine, booking_configuration, draft_data, "heavy")
    assert build().poll_once()
    owner_id, review_id = _pending_review(postgres_engine, owner_admin, case, uuid4())
    with owner_admin.begin():
        owner_admin.add(BusinessOwner(auth_user_id=uuid4(), is_active=False))
    review = ApprovalRequest(
        schema_version=1, message_type="approval_request", ticket_id=case.ticket_id, approval_id=review_id,
    )
    with Session(postgres_engine) as session:
        events = TicketEventRepository(session)
        assert events.recipients(review) == [TicketRecipient("owner", owner_id)]
        # A second customer's real Ticket cannot be paired with the first Approval.
        other = _customer_property(session, uuid4().hex)
        ticket = BookingService(session).confirm_booking(
            customer_id=other.customer_id, customer_property_id=other.id, draft=args["draft"],
            ticket_type_key=args["ticket_type_key"], request_key=f"booking:{uuid4()}",
        )
        assert events.recipients(review.model_copy(update={"ticket_id": ticket.id})) == []
        status = TicketStatusChanged(schema_version=1, message_type="ticket_status_changed", ticket_id=ticket.id)
        assert events.recipients(status) == [TicketRecipient("customer", other.customer_id)]
        session.rollback()
    ApprovalService(partial(Session, postgres_engine)).record_owner_decision(
        ticket_id=case.ticket_id, approval_id=review_id, owner_id=owner_id,
        verify_owner=BusinessOwnerRepository.can_review_ticket, decision="approved",
    )
    assert build().poll_once()
    offer = _customer_offer(postgres_engine, case)
    before = _rows(postgres_engine, case)
    with Session(postgres_engine) as session, session.begin():
        # The old review must be ignored. A bad body must not block a valid update.
        assert TicketEventRepository(session).recipients(review) == []
        send_invalid = text("SELECT pgmq.send(:queue, '{}'::jsonb)")
        bad_id = session.scalar(send_invalid, {"queue": queue_config.events_queue})
        session.execute(send_invalid, {"queue": queue_config.execution_queue})

    api = BookingApi(postgres_engine, args["ticket_type_key"])
    api.env["API_EVENT_POLL_INTERVAL_SECONDS"] = "60"
    for key, value in queue_config.model_dump(by_alias=True, exclude_unset=True).items():
        api.env[key] = str(value)
    assert api.run(
        script="tests/ticket_event_journey.py", customer_id=str(args["customer_id"]),
        ticket_id=str(case.ticket_id), approval_id=str(offer.Approval.id),
    ) == "ok"
    with Session(postgres_engine) as session:
        # MessagingConfig restricts these table suffixes to valid queue identifiers.
        assert session.scalar(text(f"SELECT count(*) FROM pgmq.q_{queue_config.events_queue}")) == 0
        assert session.scalars(text(f"SELECT msg_id FROM pgmq.a_{queue_config.events_queue}")).all() == [bad_id]
        assert session.scalars(text(f"SELECT read_ct FROM pgmq.q_{queue_config.execution_queue}")).all() == [0]
    assert _rows(postgres_engine, case) == before


@pytest.mark.skipif(not os.getenv("NEATJOY_API_PYTHON"), reason="Requires the Flask Python environment")
@pytest.mark.parametrize("queue_config", [
    MessagingConfig(execution_queue="booking_execution", events_queue="booking_events", batch_size=10),
])
@customer_decisions
def test_joy_to_ticket_closure(
    postgres_engine, build, owner_admin, booking_configuration, buildup, decision, price, quote_status, reason, queue_config,
    monkeypatch,
):
    messages = []
    acknowledge = ExecutionQueue.acknowledge

    def record_delivery(queue, delivery):
        acknowledge(queue, delivery)
        messages.append(delivery.message)

    monkeypatch.setattr(ExecutionQueue, "acknowledge", record_delivery)
    with Session(postgres_engine) as session, session.begin():
        case, target = _configure(session, count=1, workflow=_prepare_quote())
        configuration = _publish(session, booking_configuration)
    api = BookingApi(postgres_engine, target["ticket_type_key"])
    api.env["PGMQ_EXECUTION_QUEUE"] = queue_config.execution_queue
    api.env["PGMQ_EVENTS_QUEUE"] = queue_config.events_queue
    booking = api.run(buildup=buildup)
    case = replace(case, ticket_id=UUID(booking["ticket_id"]))
    with Session(postgres_engine) as session:
        ticket = session.scalars(select(Ticket)).one()
        assert ticket.id == case.ticket_id and ticket.origin_conversation_id == UUID(booking["conversation_id"])
        assert ticket.request_json["configuration"] == {key: str(value) for key, value in configuration.item_ids.items()}
    assert not _rows(postgres_engine, case)["states"]

    decisions = []
    events = []
    assert build().poll_once()
    if buildup == "heavy":
        _, review_id = _pending_review(postgres_engine, owner_admin, case, api.owner)
        # The owner test runs the Flask consumer, which acknowledges this first batch.
        events = _queued_events(postgres_engine, queue_config)
        review = api.decide(booking, "owner", "approved")
        assert review["approval_id"] == str(review_id)
        decisions.append(review_id)
        assert build().poll_once()

    waiting, offer = _waiting_offer(postgres_engine, build, case, price)
    item = api.decide(booking, "customer", decision)
    assert item["approval_id"] == str(offer.Approval.id) and item["quote_id"] == str(offer.Quote.id)
    assert (item["total_minor"], item["currency"], item["revision"]) == (price, "AUD", offer.Quote.revision)
    assert (item["scope"], item["terms"]) == (offer.Quote.scope_json, offer.Quote.terms_json)
    assert _rows(postgres_engine, case) == waiting
    assert build().poll_once()
    api.decide(booking, "customer", decision, previous=item)  # Retry the original offer after closure.
    _assert_closed_once(postgres_engine, build, case, reason)
    _assert_final_offer(postgres_engine, case, offer, quote_status, decision)

    # The HTTP client retries both confirmation and decisions, including after closure.
    decisions.append(offer.Approval.id)
    assert all(message.ticket_id == case.ticket_id for message in messages)
    assert messages[0].message_type == "ticket_created"
    assert [message.approval_id for message in messages[1:]] == decisions

    # Only open, in_progress and closed change the Ticket status, even after a second Approval.
    events.extend(_queued_events(postgres_engine, queue_config))
    changed = TicketStatusChanged(schema_version=1, message_type="ticket_status_changed", ticket_id=case.ticket_id)
    approvals = [
        ApprovalRequest(schema_version=1, message_type="approval_request", ticket_id=case.ticket_id, approval_id=key)
        for key in decisions
    ]
    assert events == [changed, changed, *approvals, changed]


@customer_decisions
def test_customer_decision_closes_booking_once(
    postgres_engine, build, owner_admin, booking_configuration, draft_data, buildup, decision, price, quote_status, reason,
):
    case, args = _confirm(postgres_engine, booking_configuration, draft_data, buildup)
    assert build().poll_once()
    if buildup == "heavy":
        _owner_decision(postgres_engine, owner_admin, case, "approved")
        assert build().poll_once()

    waiting, offer = _waiting_offer(postgres_engine, build, case, price)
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
    _assert_final_offer(postgres_engine, case, offer, quote_status, decision)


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
