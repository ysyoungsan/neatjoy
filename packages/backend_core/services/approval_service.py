"""Request a decision on an exact Quote and consume the recorded response."""

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID, uuid5

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models import Approval
from backend_core.repositories.quote import customer_requests, lock_booking_step, lock_quote_for_approval
from backend_core.repositories.step_input import reserved_response
from backend_core.schemas.statuses import ApprovalStatus


@dataclass(frozen=True)
class ApprovalResult:
    id: UUID
    decision: ApprovalStatus


class ApprovalService:
    def __init__(self, session_factory: Callable[[], Session]):
        self._session_factory = session_factory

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
            requests = customer_requests(session, quote)
            if len(requests) > 1:
                return None
            existing = requests[0] if requests else None

            if "approval" in state.outputs:
                if existing is None or approval_id != existing.id:
                    return None
                try:
                    reserved_response(session, state, job, approval_id, "approval")
                except ValueError:
                    return None
                quote.status = "accepted" if existing.decision == "approved" else "declined"
                return ApprovalResult(existing.id, existing.decision)

            if approval_id is not None or quote.status not in ("draft", "offered"):
                return None
            request_id = uuid5(ticket_id, operation_key)
            now = session.scalar(select(func.clock_timestamp()))
            if existing is not None and (existing.id != request_id or quote.status != "offered"):
                return None
            if quote.expires_at is not None and quote.expires_at <= now and (
                existing is None or existing.decision == "pending"
            ):
                return None
            if existing is None:
                quote.status = "offered"
                session.add(Approval(
                    id=request_id, ticket_id=ticket_id, requested_by_step_run_id=step_run_id,
                    target_type="Quote", target_id=quote_id, decision_maker="customer",
                    decision="pending", requested_at=now, expires_at=quote.expires_at,
                ))
            # Publish the wait first, even if a decision arrived during crash recovery.
            return ApprovalResult(request_id, "pending")
