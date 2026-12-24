"""Read-only, Ticket-scoped recovery queries in the caller's transaction."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.state import State
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.workflow import Workflow


class RecoveryRepository:
    """Load facts, not recovery decisions.

    The caller must already hold the Ticket lock in a clean transaction.
    Jobs and published Workflow definitions are immutable. Lock State, then
    Attempts, then relevant StepRuns in stable order. No writes or commits.
    """

    def __init__(self, session: Session):
        self._session = session

    def load_plan(self, ticket_id: UUID) -> tuple[State | None, dict[UUID, UUID]]:
        state = self._session.scalar(
            select(State).where(State.ticket_id == ticket_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        jobs = dict(self._session.execute(
            select(Job.id, Job.workflow_id).where(Job.ticket_id == ticket_id)
        ).all())
        return state, jobs

    def load_workflows(self, workflow_ids: set[UUID]) -> dict[UUID, dict]:
        return dict(self._session.execute(
            select(Workflow.id, Workflow.definition).where(Workflow.id.in_(workflow_ids))
        ).all())

    def load_history(
        self, job_ids: set[UUID], selected_run_ids: set[UUID],
    ) -> tuple[list[JobAttempt], list[StepRun], datetime]:
        # Read Attempts across the whole Ticket, including ended ones. The
        # history is needed to validate selected runs and detect idle Jobs
        # with prior claims. A lease expiry is not a filter on conflicts.
        attempts = list(self._session.scalars(
            select(JobAttempt).where(JobAttempt.job_id.in_(job_ids))
            .order_by(JobAttempt.id).with_for_update(of=JobAttempt)
            .execution_options(populate_existing=True)
        ).all())
        attempt_ids = {attempt.id for attempt in attempts}
        unfinished_ids = {
            attempt.id for attempt in attempts
            if attempt.status == "running" or attempt.ended_at is None
        }
        # Avoid loading unrelated historical StepRuns: selected lineage,
        # unfinished runs anywhere on the Ticket and the current Attempt's
        # complete history suffice for this assessment stage.
        runs = list(self._session.scalars(
            select(StepRun).where(
                StepRun.job_attempt_id.in_(attempt_ids),
                or_(
                    StepRun.id.in_(selected_run_ids),
                    StepRun.status == "running", StepRun.ended_at.is_(None),
                    StepRun.job_attempt_id.in_(unfinished_ids),
                ),
            ).order_by(StepRun.id).with_for_update(of=StepRun)
            .execution_options(populate_existing=True)
        ).all()) if attempts else []
        # Use the database clock only after the relevant locks are obtained.
        now = self._session.scalar(select(func.clock_timestamp()))
        return attempts, runs, now
