"""Persist and verify decisions for the exact booking or Quote under review."""

import json
from datetime import datetime
from typing import get_args
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend_core.db.models import Approval, CustomerProperty, Job, JobAttempt, JobOutput, StepRun, Ticket
from backend_core.schemas.booking import OWNER_APPROVAL_OUTPUT
from backend_core.schemas.state import StateData, StepProgress
from backend_core.schemas.statuses import ApprovalDecision

from .state import StateRepository


class ApprovalNotFound(LookupError):
    """No unique approval matches the supplied ticket and target."""


class ApprovalConflict(ValueError):
    """The approval or its target no longer permits this decision."""


class ApprovalRepository:
    """Lock approval requests in the caller's Ticket transaction."""

    def __init__(self, session: Session):
        self._session = session

    @staticmethod
    def owner_approval_id(ticket: Ticket, operation_key: str) -> UUID:
        """Bind retries and decisions to the same request and CustomerProperty link."""
        identity = json.dumps([operation_key, str(ticket.customer_property_id), ticket.request_json], sort_keys=True)
        return uuid5(ticket.id, identity)

    @staticmethod
    def quote_approval_id(ticket_id: UUID, operation_key: str) -> UUID:
        return uuid5(ticket_id, operation_key)

    @staticmethod
    def within_window(request: Approval, when: datetime) -> bool:
        return request.requested_at <= when and (request.expires_at is None or when < request.expires_at)

    @classmethod
    def timely_decision(cls, request: Approval, now: datetime) -> bool:
        return (
            request.decision in get_args(ApprovalDecision)
            and request.decided_at is not None and request.decided_at <= now
            and cls.within_window(request, request.decided_at)
        )

    def matching_requests(self, request: Approval) -> list[Approval]:
        """Lock under the Ticket lock. Two matches are enough to reject ambiguity."""
        return list(self._session.scalars(select(Approval).where(
            Approval.ticket_id == request.ticket_id, Approval.target_type == request.target_type,
            Approval.target_id == request.target_id, Approval.decision_maker == request.decision_maker,
        ).limit(2).with_for_update()))

    def lock_ticket(self, ticket_id: UUID, *, customer_id: UUID | None = None) -> Ticket:
        """Lock the Ticket first, in the same order as Worker writes."""
        query = select(Ticket).where(Ticket.id == ticket_id)
        if customer_id is not None:
            query = query.join(CustomerProperty).where(CustomerProperty.customer_id == customer_id)
        ticket = self._session.scalar(query.with_for_update().execution_options(populate_existing=True))
        if ticket is None:
            raise PermissionError("Ticket access required")
        return ticket

    def lock_decision_request(
        self, ticket: Ticket, approval_id: UUID, *, quote_id: UUID | None = None,
    ) -> Approval:
        """Bind the submitted target to the original requesting operation, including on replay."""
        owner = quote_id is None
        rows = self._session.execute(
            select(Approval, StepRun, Job.id.label("job_id"))
            .join_from(Approval, StepRun).join_from(StepRun, JobAttempt).join_from(JobAttempt, Job)
            .where(
                Approval.ticket_id == ticket.id, Job.ticket_id == ticket.id,
                Approval.decision_maker == ("owner" if owner else "customer"),
                Approval.target_type == ("Ticket" if owner else "Quote"),
                Approval.target_id == (ticket.id if owner else quote_id),
            )
            .limit(2).with_for_update(of=Approval).execution_options(populate_existing=True)
        ).all()
        if len(rows) != 1 or rows[0].Approval.id != approval_id:
            raise ApprovalNotFound("Approval does not match the requested target")
        row = rows[0]
        run = row.StepRun
        if owner:
            expected = self.owner_approval_id(ticket, run.operation_key)
        else:
            expected = self.quote_approval_id(ticket.id, run.operation_key)
        if expected != approval_id or run.operation_key != f"{row.job_id}:{run.step_key}":
            raise ApprovalConflict("Approval request has changed")
        if row.Approval.decision == "pending":
            self._check_current_request(ticket, row.Approval, row.job_id, run)
        return row.Approval

    def _check_current_request(self, ticket: Ticket, request: Approval, job_id: UUID, run: StepRun) -> None:
        state = StateRepository(self._session).latest(ticket.id)
        if state is None or ticket.execution_block is not None:
            raise ApprovalConflict("Ticket is unavailable for a decision")
        progress = StateData.model_validate(state.data)
        job = next((item for item in progress.jobs if item.id == job_id), None)
        if (progress.ticket.id != ticket.id or progress.ticket.status != "in_progress"
                or job is None or job.status not in ("running", "waiting")):
            raise ApprovalConflict("Approval Job is no longer active")
        step = next((item for item in job.steps if item.key == run.step_key), None)
        if step is None or step.status != job.status:
            raise ApprovalConflict("Approval Step is no longer active")

        # A retry can publish the Approval created by an interrupted run of this Step.
        if step.step_run_id != run.id and run.status != "failed":
            raise ApprovalConflict("Approval does not match the active Step")
        self._check_references(progress, job_id, step, request)

    def _check_references(self, progress: StateData, job_id: UUID, step: StepProgress, request: Approval) -> None:
        """Check both selected records in one read. An early response has no Approval output yet."""
        key = OWNER_APPROVAL_OUTPUT if request.decision_maker == "owner" else "approval"
        expected = {}
        if step.status == "waiting":
            expected[key] = {"entity": "Approval", "id": str(request.id)}
        elif key in progress.outputs:
            raise ApprovalConflict("Running Step already has an Approval output")
        if request.target_type == "Quote":
            expected["quote"] = {"entity": "Quote", "id": str(request.target_id)}
        if not expected:
            return

        rows = self._session.scalars(select(JobOutput).where(
            JobOutput.job_id == job_id, JobOutput.type == "reference",
            JobOutput.id.in_([progress.outputs.get(name) for name in expected]),
        ))
        outputs = {row.id: row for row in rows}
        for name, reference in expected.items():
            output = outputs.get(progress.outputs.get(name))
            if output is None or output.key != name or output.value_json != reference:
                raise ApprovalConflict("Approval target is no longer selected")
            if name == key and output.produced_by_step_run_id != step.step_run_id:
                raise ApprovalConflict("Approval does not belong to the waiting Step")
