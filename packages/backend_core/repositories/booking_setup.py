"""Publish the quote Workflow and its booking TicketType with the selected rules."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models import TicketType, Workflow
from backend_core.schemas.booking_rules import BookingRules
from backend_core.schemas.ticket import JobPlan, PlannedJob
from backend_core.schemas.workflow import WorkflowDefinition

from .context_item import ContextItemRepository


class BookingSetupRepository:
    def __init__(self, session: Session):
        self._session = session

    def publish(
        self, *, rules: BookingRules, definition: WorkflowDefinition,
        workflow_key: str, workflow_name: str, ticket_key: str, ticket_name: str,
    ) -> dict:
        """The booking publication lock covers all three writes until the caller commits."""
        versions = ContextItemRepository(self._session).publish_booking_content(rules)
        workflow = self._publish_revision(
            Workflow, workflow_key, name=workflow_name,
            definition=definition.model_dump(mode="json", exclude_unset=True),
        )
        plan = JobPlan(jobs=[PlannedJob(name=workflow.name, workflow_id=workflow.id)])
        ticket_type = self._publish_revision(
            TicketType, ticket_key, name=ticket_name, job_plan=plan.model_dump(mode="json"),
        )
        return {
            "rules": versions,
            "workflow": {"key": workflow.key, "version": workflow.version},
            "ticket_type": {"key": ticket_type.key, "version": ticket_type.version},
        }

    def _publish_revision(self, model, key: str, **values):
        """Keep old definitions and plans intact for Tickets already accepted."""
        active = self._session.scalars(
            select(model).where(model.key == key, model.is_active).with_for_update()
            .execution_options(populate_existing=True)
        ).one_or_none()
        if active is not None:
            if all(getattr(active, field) == value for field, value in values.items()):
                return active
            active.is_active = False
            self._session.flush()  # Release the unique active TicketType key before inserting.

        latest = self._session.scalar(select(func.max(model.version)).where(model.key == key))
        revision = model(key=key, version=(latest or 0) + 1, is_active=True, **values)
        self._session.add(revision)
        self._session.flush()
        return revision
