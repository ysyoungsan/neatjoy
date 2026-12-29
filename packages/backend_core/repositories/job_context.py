"""Choose Workflow context on first claim and verify the saved selection on resume."""

from collections import defaultdict
from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend_core.db.models import ContextItem, JobContext, JobContextItem
from backend_core.schemas.state import JobProgress
from backend_core.schemas.workflow import WorkflowDefinition


class JobContextRepository:
    """Select, pin and reuse versioned context in the current transaction."""

    def __init__(self, session: Session):
        self._session = session

    @staticmethod
    def _requirements(workflow: WorkflowDefinition) -> dict[str, bool]:
        """A key required by any Step is required for the Job."""
        keys = {}
        for step in workflow.steps:
            for item in step.inputs:
                if item.source == "context":
                    keys[item.key] = item.required or keys.get(item.key, False)
        return keys

    def select_contexts(
        self, jobs: Iterable[tuple[JobProgress, WorkflowDefinition]], *, for_claim: bool = False,
    ) -> dict[UUID, list[UUID] | None]:
        """Return eligible Jobs and the item IDs to pin, or None if no write is needed.

        Discovery batches a whole page. The claimant repeats the selection under
        the Ticket lock and holds the selected active versions until commit.
        """
        eligible: dict[UUID, list[UUID] | None] = {}
        pending = {}
        active_keys = set()
        for job, workflow in jobs:
            keys = self._requirements(workflow)
            if not keys:
                if job.job_context_id is None:
                    eligible[job.id] = None
                continue
            pending[job.id] = (job, keys)
            if job.status == "idle":
                active_keys.update(keys)
        if not pending:
            return eligible

        active = defaultdict(list)
        if active_keys:
            query = select(ContextItem.key, ContextItem.id).where(
                ContextItem.key.in_(active_keys), ContextItem.is_active,
            ).order_by(ContextItem.id)
            if for_claim:
                query = query.with_for_update(read=True)
            for row in self._session.execute(query):
                active[row.key].append(row.id)

        # An empty selection still records that optional keys were absent.
        saved = {}
        pinned = defaultdict(lambda: defaultdict(list))
        for row in self._session.execute(
            select(JobContext.job_id, JobContext.id.label("context_id"), ContextItem.key, ContextItem.id.label("item_id"))
            .outerjoin(JobContextItem, JobContextItem.job_context_id == JobContext.id)
            .outerjoin(ContextItem, ContextItem.id == JobContextItem.context_item_id)
            .where(JobContext.job_id.in_(pending))
        ):
            saved[row.job_id] = row.context_id
            if row.item_id is not None:
                pinned[row.job_id][row.key].append(row.item_id)

        for job_id, (job, keys) in pending.items():
            if job.status == "idle":
                if job.job_context_id is not None or job_id in saved:
                    continue
                items = active
            else:
                if job.job_context_id is None or saved.get(job_id) != job.job_context_id:
                    continue
                items = pinned[job_id]
                if items.keys() - keys.keys():
                    continue
            if any(len(items[key]) > 1 or (required and not items[key]) for key, required in keys.items()):
                continue
            eligible[job_id] = [items[key][0] for key in keys if items[key]] if job.status == "idle" else None
        return eligible

    def pin_job_context(self, job: JobProgress, workflow: WorkflowDefinition) -> UUID | None:
        """Stage a new selection in the claim transaction, or reuse the original ID."""
        choices = self.select_contexts([(job, workflow)], for_claim=True)
        if job.id not in choices:
            raise ValueError("Missing, ambiguous or inconsistent Job context")
        item_ids = choices[job.id]
        if item_ids is None:
            return job.job_context_id
        context = JobContext(job_id=job.id)
        self._session.add(context)
        self._session.flush()
        self._session.add_all(JobContextItem(job_context_id=context.id, context_item_id=item_id) for item_id in item_ids)
        self._session.flush()
        return context.id
