"""Ticket-scoped persistence for booking Quotes and their approval."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models import (
    Approval, ContextItem, CustomerProperty, Job, JobAttempt, JobContextItem, JobOutput, Quote, StepRun, Ticket,
)
from backend_core.schemas.booking import QUOTE_APPROVAL_HANDLER
from backend_core.schemas.booking_rules import PRICING_RULES_KEY
from backend_core.schemas.state import JobProgress, StateData

from .claim import load_workflows
from .state import StateRepository


def lock_booking_step(
    session: Session, *, ticket_id: UUID, step_run_id: UUID, operation_key: str,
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
    if session.scalar(query.with_for_update()) is None:
        return None

    job_id = session.scalar(
        select(Job.id).join(JobAttempt).join(StepRun).where(
            Job.ticket_id == ticket_id, JobAttempt.status == "running",
            JobAttempt.lease_expires_at > func.clock_timestamp(),
            StepRun.id == step_run_id, StepRun.operation_key == operation_key, StepRun.status == "running",
        )
    )
    if job_id is None:
        return None
    state = StateRepository(session).latest(ticket_id)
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


def lock_validated_booking(
    session: Session, *, ticket_id: UUID, step_run_id: UUID, operation_key: str,
    request_json: dict, pricing_json: dict,
) -> bool:
    locked = lock_booking_step(
        session, ticket_id=ticket_id, step_run_id=step_run_id, operation_key=operation_key,
        request_json=request_json,
    )
    if locked is None:
        return False
    _, job = locked
    if not any(step.key == "validate_request" and step.outcome == "valid" for step in job.steps):
        return False

    # Only this Job's pinned price list can authorise the amount, even after deactivation.
    return session.scalar(
        select(ContextItem.id).join(JobContextItem).where(
            JobContextItem.job_context_id == job.job_context_id, ContextItem.key == PRICING_RULES_KEY,
            ContextItem.content_json == pricing_json,
        )
    ) is not None


def latest_quote(session: Session, ticket_id: UUID) -> Quote | None:
    """Read the current revision after locking its Ticket."""
    return session.scalar(
        select(Quote).where(Quote.ticket_id == ticket_id)
        .order_by(Quote.revision.desc()).limit(1).with_for_update()
    )


def lock_quote_for_approval(
    session: Session, state: StateData, job: JobProgress, quote_id: UUID,
) -> Quote | None:
    """Only the approval Step may offer the current, selected revision."""
    step = next(s for s in job.steps if s.status == "running")
    workflow = load_workflows(session, {job.workflow_id})[job.workflow_id]
    if not any(s.key == step.key and s.type == "approval" and s.handler == QUOTE_APPROVAL_HANDLER
               for s in workflow.steps):
        return None
    selected = session.scalar(select(JobOutput.id).where(
        JobOutput.id == state.outputs.get("quote"), JobOutput.key == "quote", JobOutput.type == "reference",
        JobOutput.value_json == {"entity": "Quote", "id": str(quote_id)},
    ))
    if selected is None:
        return None
    quote = latest_quote(session, state.ticket.id)
    return quote if quote is not None and quote.id == quote_id else None


def customer_requests(session: Session, quote: Quote) -> list[Approval]:
    """Two matches are enough to reject an ambiguous request."""
    return list(session.scalars(select(Approval).where(
        Approval.ticket_id == quote.ticket_id, Approval.target_type == "Quote",
        Approval.target_id == quote.id, Approval.decision_maker == "customer",
    ).limit(2).with_for_update()))
