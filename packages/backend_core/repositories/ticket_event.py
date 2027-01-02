"""Resolve internal update recipients from the exact records named by the Worker."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from backend_core.db.models import (
    Approval, BusinessOwner, CustomerProperty, InputRequest, Job, JobAttempt, Quote, StepRun, Ticket,
)
from backend_core.repositories.approval import ApprovalRepository
from backend_core.schemas.queue_message import (
    ApprovalRequest, InputRequestMessage, TicketEventMessage, TicketStatusChanged,
)


@dataclass(frozen=True)
class TicketRecipient:
    role: Literal["customer", "owner"]
    id: UUID


class TicketEventRepository:
    def __init__(self, session: Session):
        self._session = session

    def recipients(self, message: TicketEventMessage) -> list[TicketRecipient]:
        """Use the Ticket's exact customer link. Internal Tickets have no customer."""
        query = (
            select(CustomerProperty.customer_id)
            .join_from(Ticket, CustomerProperty)
            .where(Ticket.id == message.ticket_id)
        )
        if isinstance(message, (ApprovalRequest, InputRequestMessage)):
            # The Worker may still be saving the wait. Check the originating StepRun directly.
            query = (
                query.join_from(Ticket, Job).join_from(Job, JobAttempt).join_from(JobAttempt, StepRun)
                .where(Ticket.execution_block.is_(None))
            )
            if isinstance(message, ApprovalRequest):
                return self._approval_recipients(query, message)
            query = query.join_from(StepRun, InputRequest).where(
                InputRequest.id == message.input_request_id, InputRequest.status == "pending",
                InputRequest.responded_at.is_(None), InputRequest.response_json.is_(None),
                StepRun.status.in_(("running", "yielded")),
            )
        elif not isinstance(message, TicketStatusChanged):
            raise ValueError("Unsupported Ticket event")
        customer_id = self._session.scalar(query)
        return [TicketRecipient("customer", customer_id)] if customer_id else []

    def _approval_recipients(self, query, message: ApprovalRequest) -> list[TicketRecipient]:
        row = self._session.execute(
            query.add_columns(Approval.decision_maker)
            .join_from(StepRun, Approval)
            .outerjoin(Quote, Quote.id == ApprovalRepository.current_quote_id())
            .where(
                Approval.id == message.approval_id, Approval.ticket_id == Ticket.id,
                ApprovalRepository.pending_filter(),
                or_(
                    and_(Approval.decision_maker == "owner", Approval.target_type == "Ticket",
                         Approval.target_id == Ticket.id),
                    and_(Approval.decision_maker == "customer", Approval.target_type == "Quote",
                         ApprovalRepository.offered_quote_filter()),
                ),
            )
        ).one_or_none()
        if row is None:
            return []
        if row.decision_maker == "customer":
            return [TicketRecipient("customer", row.customer_id)]
        return self.active_owners()

    def active_owners(self) -> list[TicketRecipient]:
        # NeatJoy has one business. Only its active owners can review requests.
        owners = self._session.scalars(select(BusinessOwner.id).where(BusinessOwner.is_active))
        return [TicketRecipient("owner", owner_id) for owner_id in owners]
