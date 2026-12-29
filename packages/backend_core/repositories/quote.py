"""Ticket-scoped persistence for the first booking Quote."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models import ContextItem, Job, JobAttempt, JobContextItem, Quote, StepRun, Ticket
from backend_core.schemas.booking_rules import PRICING_RULES_KEY
from backend_core.schemas.state import StateData

from .state import StateRepository


def lock_validated_booking(
    session: Session, *, ticket_id: UUID, step_run_id: UUID, operation_key: str,
    request_json: dict, pricing_json: dict,
) -> bool:
    """Serialise draft creation with other claims, recovery and Ticket changes."""
    ticket = session.scalar(select(Ticket.id).where(
        Ticket.id == ticket_id, Ticket.execution_block.is_(None),
        Ticket.customer_property_id.is_not(None), Ticket.request_json == request_json,
    ).with_for_update())
    if ticket is None:
        return False

    job_id = session.scalar(
        select(Job.id).join(JobAttempt).join(StepRun).where(
            Job.ticket_id == ticket_id, JobAttempt.status == "running",
            JobAttempt.lease_expires_at > func.clock_timestamp(),
            StepRun.id == step_run_id, StepRun.operation_key == operation_key, StepRun.status == "running",
        )
    )
    if job_id is None:
        return False
    state = StateRepository(session).latest(ticket_id)
    if state is None:
        return False
    progress = StateData.model_validate(state.data)
    job = next((job for job in progress.jobs if job.id == job_id), None)
    if not (
        progress.ticket.id == ticket_id and progress.ticket.status == "in_progress"
        and job is not None and job.status == "running"
        and any(step.step_run_id == step_run_id and step.status == "running" for step in job.steps)
        and any(step.key == "validate_request" and step.outcome == "valid" for step in job.steps)
    ):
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
