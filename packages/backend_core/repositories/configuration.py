"""Publish rule, Workflow and TicketType revisions in the caller's transaction."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models import TicketType, Workflow
from backend_core.schemas.booking_rules import BookingRules
from backend_core.schemas.setup import TicketTypeConfig, WorkflowConfig
from backend_core.schemas.ticket import JobPlan, PlannedJob

from .context_item import ContextItemRepository


class ConfigurationRepository:
    def __init__(self, session: Session):
        self._session = session

    def publish(
        self, *, rules: BookingRules, workflows: dict[str, WorkflowConfig],
        ticket_types: dict[str, TicketTypeConfig],
    ) -> dict[str, dict[str, int]]:
        """The booking publication lock covers all three writes until the caller commits."""
        versions = ContextItemRepository(self._session).publish_booking_content(rules)
        published_workflows = self._publish_revisions(Workflow, {
            key: {"name": item.name, "definition": item.definition.model_dump(mode="json", exclude_unset=True)}
            for key, item in workflows.items()
        })
        plans = {}
        for key, item in ticket_types.items():
            plan = JobPlan(jobs=[
                PlannedJob(name=job.name, workflow_id=published_workflows[job.workflow_key].id)
                for job in item.job_plan.jobs
            ])
            plans[key] = {"name": item.name, "job_plan": plan.model_dump(mode="json")}
        published_types = self._publish_revisions(TicketType, plans)
        return {
            "rules": versions,
            "workflows": {key: item.version for key, item in published_workflows.items()},
            "ticket_types": {key: item.version for key, item in published_types.items()},
        }

    def _publish_revisions(self, model, records: dict[str, dict]):
        """Keep old definitions and plans intact for Tickets already accepted."""
        rows = self._session.scalars(
            select(model).where(model.key.in_(records), model.is_active).with_for_update()
            .execution_options(populate_existing=True)
        )
        active = {}
        for row in rows:
            if row.key in active:
                raise ValueError(f"Multiple active {model.__name__} revisions for {row.key}")
            active[row.key] = row

        changed = {
            key: values for key, values in records.items()
            if key not in active or any(getattr(active[key], field) != value for field, value in values.items())
        }
        if not changed:
            return active

        latest = self._session.execute(
            select(model.key, func.max(model.version).label("version"))
            .where(model.key.in_(changed)).group_by(model.key)
        )
        versions = {row.key: row.version for row in latest}
        for key in changed.keys() & active.keys():
            active[key].is_active = False
        self._session.flush()  # Release unique active keys before inserting replacements.
        for key, values in changed.items():
            active[key] = model(key=key, version=versions.get(key, 0) + 1, is_active=True, **values)
            self._session.add(active[key])
        self._session.flush()
        return active
