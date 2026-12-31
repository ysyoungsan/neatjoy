"""Ticket-scoped persistence for booking Quotes and their approval."""

from typing import get_args
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from backend_core.db.models import (
    Approval, ContextItem, CustomerProperty, Job, JobAttempt, JobContextItem, JobOutput, Quote, StepRun, Ticket,
)
from backend_core.schemas.approval import IssuedQuoteStatus
from backend_core.schemas.booking import OWNER_APPROVAL_OUTPUT, QUOTE_APPROVAL_HANDLER
from backend_core.schemas.booking_rules import BookingConfiguration, PRICING_RULES_KEY, PricingRules
from backend_core.schemas.state import JobProgress, StateData

from .approval import ApprovalRepository
from .claim import ClaimRepository
from .customer import CustomerRepository
from .state import StateRepository


class QuoteRepository:
    """Read and lock booking evidence and Quotes in one transaction."""

    def __init__(self, session: Session):
        self._session = session
        self._claims = ClaimRepository(session)

    def customer_history(
        self, *, customer_id: UUID, limit: int, offset: int, ticket_id: UUID | None = None,
    ):
        """Read issued revisions independently of whether they still permit a decision."""
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise ValueError("Invalid history page")

        # The decision can commit before the Worker changes the Quote status.
        decision_id = (
            select(Approval.id).where(
                Approval.ticket_id == Quote.ticket_id, Approval.target_type == "Quote",
                Approval.target_id == Quote.id, Approval.decision_maker == "customer",
                Approval.decided_at.is_not(None),
            )
            .order_by(Approval.decided_at, Approval.id).limit(1).correlate(Quote).scalar_subquery()
        )
        query = (
            CustomerRepository.ticket_properties(customer_id)
            .add_columns(Quote, Approval.decision, Approval.decided_at)
            .join_from(Ticket, Quote, Quote.ticket_id == Ticket.id)
            .join_from(Quote, Approval, Approval.id == decision_id, isouter=True)
            .where(Quote.status.in_(get_args(IssuedQuoteStatus)))
            .order_by(Quote.created_at.desc(), Quote.ticket_id, Quote.revision.desc())
            .offset(offset).limit(limit + 1)
        )
        if ticket_id is not None:
            query = query.where(Ticket.id == ticket_id)
        rows = self._session.execute(query).all()
        return rows[:limit], offset + limit if len(rows) > limit else None

    def lock_booking_step(
        self, *, ticket_id: UUID, step_run_id: UUID, operation_key: str,
        request_json: dict | None = None, customer_id: UUID | None = None,
    ) -> tuple[StateData, JobProgress] | None:
        """Serialise business writes with claims, recovery and Ticket changes."""
        query = select(Ticket.id).where(
            Ticket.id == ticket_id, Ticket.execution_block.is_(None),
            Ticket.customer_property_id.is_not(None),
        )
        if request_json is not None:
            query = query.where(Ticket.request_json == request_json)
        if customer_id is not None:
            query = query.join(CustomerProperty).where(CustomerProperty.customer_id == customer_id)
        if self._session.scalar(query.with_for_update()) is None:
            return None

        job_id = self._session.scalar(
            select(Job.id).join(JobAttempt).join(StepRun).where(
                Job.ticket_id == ticket_id, JobAttempt.status == "running",
                JobAttempt.lease_expires_at > func.clock_timestamp(),
                StepRun.id == step_run_id, StepRun.operation_key == operation_key, StepRun.status == "running",
            )
        )
        if job_id is None:
            return None
        state = StateRepository(self._session).latest(ticket_id)
        if state is None:
            return None
        progress = StateData.model_validate(state.data)
        job = next((job for job in progress.jobs if job.id == job_id), None)
        if not (
            progress.ticket.id == ticket_id and progress.ticket.status == "in_progress"
            and job is not None and job.status == "running"
            and any(step.step_run_id == step_run_id and step.status == "running" for step in job.steps)
        ):
            return None
        return progress, job

    @staticmethod
    def validation_outcome(job: JobProgress) -> str | None:
        return next((step.outcome for step in job.steps if step.key == "validate_request"), None)

    def _owner_approved(self, state: StateData, job: JobProgress) -> bool:
        """Recheck the owner's decision before pricing the reviewed booking."""
        output = self._session.execute(
            select(JobOutput.value_json, StepRun.step_key, StepRun.operation_key)
            .join_from(JobOutput, StepRun)
            .where(
                JobOutput.id == state.outputs.get(OWNER_APPROVAL_OUTPUT), JobOutput.job_id == job.id,
                JobOutput.key == OWNER_APPROVAL_OUTPUT, JobOutput.type == "reference", StepRun.status == "yielded",
            )
        ).one_or_none()
        if output is None or not any(step.key == output.step_key and step.outcome == "approved" for step in job.steps):
            return False
        ticket = self._session.get(Ticket, state.ticket.id)
        request_id = ApprovalRepository.owner_approval_id(ticket, output.operation_key)
        if output.value_json != {"entity": "Approval", "id": str(request_id)}:
            return False
        approval = self._session.scalar(select(Approval).where(
            Approval.id == request_id, Approval.ticket_id == ticket.id, Approval.decision_maker == "owner",
            Approval.target_type == "Ticket", Approval.target_id == ticket.id, Approval.decision == "approved",
        ).with_for_update())
        return approval is not None and ApprovalRepository.timely_decision(
            approval, self._session.scalar(select(func.clock_timestamp()))
        )

    def lock_validated_booking(
        self, *, ticket_id: UUID, step_run_id: UUID, operation_key: str,
        request_json: dict, pricing_rules: BookingConfiguration | PricingRules,
    ) -> bool:
        locked = self.lock_booking_step(
            ticket_id=ticket_id, step_run_id=step_run_id, operation_key=operation_key,
            request_json=request_json,
        )
        if locked is None:
            return False
        state, job = locked
        outcome = self.validation_outcome(job)
        if outcome != "valid" and not (outcome == "owner_review_required" and self._owner_approved(state, job)):
            return False

        # Verify every input that could change the amount, including the service's plan selection.
        if isinstance(pricing_rules, BookingConfiguration):
            contents = pricing_rules.rules.model_dump(mode="json")
            matches = [
                and_(ContextItem.id == pricing_rules.item_ids[key], ContextItem.key == key,
                     ContextItem.kind == "rule", ContextItem.content_json == value)
                for key, value in contents.items()
            ]
            return self._session.scalar(
                select(func.count()).select_from(ContextItem).join(JobContextItem)
                .where(JobContextItem.job_context_id == job.job_context_id, or_(*matches))
            ) == len(matches)

        return self._session.scalar(
            select(ContextItem.id).join(JobContextItem).where(
                JobContextItem.job_context_id == job.job_context_id, ContextItem.key == PRICING_RULES_KEY,
                ContextItem.content_json == pricing_rules.model_dump(mode="json", exclude_unset=True),
            )
        ) is not None

    def latest_quote(self, ticket_id: UUID) -> Quote | None:
        """Read the current revision after locking its Ticket."""
        return self._session.scalar(
            select(Quote).where(Quote.ticket_id == ticket_id)
            .order_by(Quote.revision.desc()).limit(1).with_for_update()
        )

    def is_approval_step(self, job: JobProgress, handler: str) -> bool:
        step = next(s for s in job.steps if s.status == "running")
        workflow = self._claims.load_workflows({job.workflow_id})[job.workflow_id]
        return any(s.key == step.key and s.type == "approval" and s.handler == handler for s in workflow.steps)

    def lock_quote_for_approval(
        self, state: StateData, job: JobProgress, quote_id: UUID,
    ) -> Quote | None:
        """Only the approval Step may offer the current, selected revision."""
        if not self.is_approval_step(job, QUOTE_APPROVAL_HANDLER):
            return None
        selected = self._session.scalar(select(JobOutput.id).where(
            JobOutput.id == state.outputs.get("quote"), JobOutput.key == "quote", JobOutput.type == "reference",
            JobOutput.value_json == {"entity": "Quote", "id": str(quote_id)},
        ))
        if selected is None:
            return None
        quote = self.latest_quote(state.ticket.id)
        return quote if quote is not None and quote.id == quote_id else None
