"""Request and resume owner assessments and customer Quote decisions."""

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID, uuid5

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models import Approval, Quote, Ticket
from backend_core.repositories.approval import matching_requests, owner_approval_id
from backend_core.repositories.quote import (
    is_approval_step, lock_booking_step, lock_quote_for_approval, validation_outcome,
)
from backend_core.repositories.step_input import reserved_response
from backend_core.schemas.booking import BookingRequest, OWNER_APPROVAL_HANDLER, OWNER_APPROVAL_OUTPUT
from backend_core.schemas.state import JobProgress, StateData
from backend_core.schemas.statuses import ApprovalStatus


@dataclass(frozen=True)
class ApprovalResult:
    id: UUID
    decision: ApprovalStatus


class ApprovalService:
    def __init__(self, session_factory: Callable[[], Session]):
        self._session_factory = session_factory

    def request_owner_approval(
        self, *, ticket_id: UUID, step_run_id: UUID, operation_key: str,
        request: BookingRequest, approval_id: UUID | None = None,
    ) -> ApprovalResult | None:
        """Review the original request before any Quote is generated."""
        with self._session_factory() as session, session.begin():
            locked = lock_booking_step(
                session, ticket_id=ticket_id, step_run_id=step_run_id,
                operation_key=operation_key, request_json=request.model_dump(mode="json"),
            )
            if locked is None:
                return None
            state, job = locked
            if (validation_outcome(job) != "owner_review_required"
                    or not is_approval_step(session, job, OWNER_APPROVAL_HANDLER)):
                return None
            ticket = session.get(Ticket, ticket_id)
            review = Approval(
                id=owner_approval_id(ticket, operation_key), ticket_id=ticket_id,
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
            locked = lock_booking_step(
                session, ticket_id=ticket_id, step_run_id=step_run_id,
                operation_key=operation_key, customer_id=customer_id,
            )
            if locked is None:
                return None
            state, job = locked
            quote = lock_quote_for_approval(session, state, job, quote_id)
            if quote is None:
                return None
            request = Approval(
                id=uuid5(ticket_id, operation_key), ticket_id=ticket_id, requested_by_step_run_id=step_run_id,
                target_type="Quote", target_id=quote_id, decision_maker="customer",
                decision="pending", expires_at=quote.expires_at,
            )
            return self._request(session, state, job, request, "approval", approval_id, quote)

    @staticmethod
    def _request(
        session: Session, state: StateData, job: JobProgress, request: Approval,
        output_key: str, approval_id: UUID | None, quote: Quote | None = None,
    ) -> ApprovalResult | None:
        requests = matching_requests(session, request)
        if len(requests) > 1:
            return None
        existing = requests[0] if requests else None

        if output_key in state.outputs:
            if existing is None or approval_id != existing.id:
                return None
            try:
                reserved_response(session, state, job, approval_id, "approval")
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
        # Publish the wait first, even if a decision arrived during crash recovery.
        return ApprovalResult(request.id, "pending")
