"""Request, record and resume owner assessments and customer Quote decisions."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import get_args
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.config import DEFAULT_MESSAGING, MessagingConfig
from backend_core.db.models import Approval, Quote, Ticket
from backend_core.repositories.approval import ApprovalConflict, ApprovalRepository
from backend_core.repositories.pgmq import PgmqRepository
from backend_core.repositories.quote import QuoteRepository
from backend_core.repositories.step_input import StepInputRepository
from backend_core.schemas.approval import PendingOwnerReview, PendingOwnerReviews, PendingQuote, PendingQuotes
from backend_core.schemas.booking import (
    BOOKING_REQUEST, BookingPreferences, BookingRequest, LegacyBookingRequest, OWNER_APPROVAL_HANDLER, OWNER_APPROVAL_OUTPUT,
)
from backend_core.schemas.conversation import PropertyOption
from backend_core.schemas.queue_message import MESSAGE_SCHEMA_VERSION, ApprovalDecided, ApprovalRequest
from backend_core.schemas.state import JobProgress, StateData
from backend_core.schemas.statuses import ApprovalDecision, ApprovalStatus


@dataclass(frozen=True)
class ApprovalResult:
    id: UUID
    decision: ApprovalStatus
    # A replay returns the same decision, but must not trigger another notification.
    new_decision: bool = field(default=False, compare=False)


class ApprovalService:
    def __init__(self, session_factory: Callable[[], Session], *, messaging: MessagingConfig = DEFAULT_MESSAGING):
        self._session_factory = session_factory
        self._messaging = messaging

    @staticmethod
    def _approval_details(row) -> dict:
        approval = row.Approval
        return dict(
            ticket_id=approval.ticket_id, approval_id=approval.id, requested_at=approval.requested_at,
            approval_expires_at=approval.expires_at, property=PropertyOption.model_validate(row),
        )

    def pending_quotes(
        self, *, customer_id: UUID, limit: int, offset: int, ticket_id: UUID | None = None,
    ) -> PendingQuotes:
        """Return the issued scope and price, without recalculating under today's rules."""
        with self._session_factory() as session:
            rows, next_offset = ApprovalRepository(session).pending_quotes(
                customer_id, ticket_id=ticket_id, limit=limit, offset=offset,
            )
            quotes = [
                PendingQuote.from_quote(row.Quote, **self._approval_details(row))
                for row in rows
            ]
            return PendingQuotes(quotes=quotes, next_offset=next_offset)

    def pending_owner_reviews(
        self, *, owner_id: UUID, limit: int, offset: int, ticket_id: UUID | None = None,
    ) -> PendingOwnerReviews:
        """Show the original booking answers without internal configuration or execution data."""
        with self._session_factory() as session:
            rows, next_offset = ApprovalRepository(session).pending_owner_reviews(
                owner_id, ticket_id=ticket_id, limit=limit, offset=offset,
            )
            reviews = []
            for row in rows:
                booking = BOOKING_REQUEST.validate_python(row.Ticket.request_json)
                details = booking.model_dump(mode="json", include=set(BookingPreferences.model_fields))
                if isinstance(booking, BookingRequest):
                    details["assessment"] = booking.assessment
                else:
                    details["condition_flags"] = booking.condition_flags
                reviews.append(PendingOwnerReview(
                    **self._approval_details(row), service=booking.service, frequency=booking.frequency,
                    bathroom_count=booking.bathroom_count, **details,
                ))
            return PendingOwnerReviews(reviews=reviews, next_offset=next_offset)

    def request_owner_approval(
        self, *, ticket_id: UUID, step_run_id: UUID, operation_key: str,
        request: BookingRequest | LegacyBookingRequest, approval_id: UUID | None = None,
    ) -> ApprovalResult | None:
        """Review the original request before any Quote is generated."""
        with self._session_factory() as session, session.begin():
            quotes = QuoteRepository(session)
            locked = quotes.lock_booking_step(
                ticket_id=ticket_id, step_run_id=step_run_id,
                operation_key=operation_key, request_json=request.model_dump(mode="json"),
            )
            if locked is None:
                return None
            state, job = locked
            if (quotes.validation_outcome(job) != "owner_review_required"
                    or not quotes.is_approval_step(job, OWNER_APPROVAL_HANDLER)):
                return None
            ticket = session.get(Ticket, ticket_id)
            review = Approval(
                id=ApprovalRepository.owner_approval_id(ticket, operation_key), ticket_id=ticket_id,
                requested_by_step_run_id=step_run_id, target_type="Ticket", target_id=ticket_id,
                decision_maker="owner", decision="pending",
            )
            return self._request(session, state, job, review, OWNER_APPROVAL_OUTPUT, approval_id)

    def request_quote_approval(
        self, *, ticket_id: UUID, step_run_id: UUID, operation_key: str,
        customer_id: UUID, quote_id: UUID, approval_id: UUID | None = None,
    ) -> ApprovalResult | None:
        """Offer once, then resume only from the selected customer decision."""
        if not isinstance(customer_id, UUID):
            return None
        with self._session_factory() as session, session.begin():
            quotes = QuoteRepository(session)
            locked = quotes.lock_booking_step(
                ticket_id=ticket_id, step_run_id=step_run_id,
                operation_key=operation_key, customer_id=customer_id,
            )
            if locked is None:
                return None
            state, job = locked
            quote = quotes.lock_quote_for_approval(state, job, quote_id)
            if quote is None:
                return None
            request = Approval(
                id=ApprovalRepository.quote_approval_id(ticket_id, operation_key),
                ticket_id=ticket_id, requested_by_step_run_id=step_run_id,
                target_type="Quote", target_id=quote_id, decision_maker="customer",
                decision="pending", expires_at=quote.expires_at,
            )
            return self._request(session, state, job, request, "approval", approval_id, quote)

    def _request(
        self, session: Session, state: StateData, job: JobProgress, request: Approval,
        output_key: str, approval_id: UUID | None, quote: Quote | None = None,
    ) -> ApprovalResult | None:
        requests = ApprovalRepository(session).matching_requests(request)
        if len(requests) > 1:
            return None
        existing = requests[0] if requests else None

        if output_key in state.outputs:
            if existing is None or approval_id != existing.id:
                return None
            try:
                StepInputRepository(session).reserved_response(state, job, approval_id, "approval")
            except ValueError:
                return None
            if quote is not None:
                quote.status = "accepted" if existing.decision == "approved" else "declined"
            return ApprovalResult(existing.id, existing.decision)

        if approval_id is not None or (existing is not None and existing.id != request.id):
            return None
        if quote is not None:
            allowed = ("offered",) if existing is not None else ("draft", "offered")
            if quote.status not in allowed:
                return None
        now = session.scalar(select(func.clock_timestamp()))
        if request.expires_at is not None and request.expires_at <= now and (
            existing is None or existing.decision == "pending"
        ):
            return None
        if existing is None:
            if quote is not None:
                quote.status = "offered"
            request.requested_at = now
            session.add(request)
            session.flush()
            PgmqRepository(session, self._messaging).send(
                self._messaging.events_queue,
                ApprovalRequest(
                    schema_version=MESSAGE_SCHEMA_VERSION, message_type="approval_request",
                    ticket_id=request.ticket_id, approval_id=request.id,
                ),
            )
        # Publish the wait first, even if a decision arrived during crash recovery.
        return ApprovalResult(request.id, "pending")

    def record_owner_decision(
        self, *, ticket_id: UUID, approval_id: UUID, owner_id: UUID,
        verify_owner: Callable[[Session, UUID, UUID], bool], decision: ApprovalDecision,
    ) -> ApprovalResult:
        """Verify the business owner locally on every submission, including retries."""
        self._validate_decision(ticket_id, approval_id, decision)
        with self._session_factory() as session, session.begin():
            if (not isinstance(owner_id, UUID) or not callable(verify_owner)
                    or verify_owner(session, owner_id, ticket_id) is not True):
                raise PermissionError("Owner authorisation required")
            approvals = ApprovalRepository(session)
            ticket = approvals.lock_ticket(ticket_id)
            request = approvals.lock_decision_request(ticket, approval_id)
            return self._record_decision(session, request, decision)

    def record_quote_decision(
        self, *, ticket_id: UUID, approval_id: UUID, quote_id: UUID,
        customer_id: UUID, decision: ApprovalDecision,
    ) -> ApprovalResult:
        """Use the authenticated customer's ID and the exact Quote they reviewed."""
        self._validate_decision(ticket_id, approval_id, decision)
        if not isinstance(customer_id, UUID):
            raise PermissionError("Customer authorisation required")
        if not isinstance(quote_id, UUID):
            raise ValueError("Quote ID required")
        with self._session_factory() as session, session.begin():
            approvals = ApprovalRepository(session)
            ticket = approvals.lock_ticket(ticket_id, customer_id=customer_id)
            request = approvals.lock_decision_request(ticket, approval_id, quote_id=quote_id)
            quote = QuoteRepository(session).latest_quote(ticket_id)
            if quote is None or quote.id != quote_id:
                raise ApprovalConflict("Quote is no longer current")
            return self._record_decision(session, request, decision, quote)

    @staticmethod
    def _validate_decision(ticket_id: UUID, approval_id: UUID, decision: ApprovalDecision) -> None:
        if not isinstance(ticket_id, UUID) or not isinstance(approval_id, UUID):
            raise TypeError("Ticket and Approval IDs must be UUIDs")
        if decision not in get_args(ApprovalDecision):
            raise ValueError("Expected approved or declined")

    def _record_decision(
        self, session: Session, request: Approval, decision: ApprovalDecision, quote: Quote | None = None,
    ) -> ApprovalResult:
        """Only the first response writes. The Worker applies it on resumption."""
        if request.decision != "pending":
            if request.decision != decision:
                raise ApprovalConflict("Approval already has a different decision")
            return ApprovalResult(request.id, decision)

        now = session.scalar(select(func.clock_timestamp()))
        if quote is not None:
            if quote.status != "offered" or (quote.expires_at is not None and quote.expires_at <= now):
                raise ApprovalConflict("Quote is not open for a decision")
        if not ApprovalRepository.within_window(request, now):
            raise ApprovalConflict("Approval is not open for a decision")
        request.decision = decision
        request.decided_at = now
        session.flush()
        PgmqRepository(session, self._messaging).send(
            self._messaging.execution_queue,
            ApprovalDecided(
                schema_version=MESSAGE_SCHEMA_VERSION, message_type="approval_decided",
                ticket_id=request.ticket_id, approval_id=request.id,
            ),
        )
        return ApprovalResult(request.id, decision, new_decision=True)
