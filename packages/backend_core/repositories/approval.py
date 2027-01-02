"""Persist and verify decisions for the exact booking or Quote under review."""

import json
from datetime import datetime
from typing import get_args
from uuid import UUID, uuid5

from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, aliased

from backend_core.db.models import (
    Approval, BusinessOwner, CustomerProperty, Job, JobAttempt, JobOutput, Property, Quote, State, StepRun, Ticket,
)
from backend_core.schemas.booking import OWNER_APPROVAL_OUTPUT
from backend_core.schemas.state import StateData, StepProgress
from backend_core.schemas.statuses import ApprovalDecision

from .customer import CustomerRepository
from .state import StateRepository


class ApprovalNotFound(LookupError):
    """No unique approval matches the supplied ticket and target."""


class ApprovalConflict(ValueError):
    """The approval or its target no longer permits this decision."""


class ApprovalRepository:
    """Read pending requests without locks and recheck under lock when recording a decision."""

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

    @staticmethod
    def current_quote_id():
        latest = aliased(Quote)
        return (
            select(latest.id).where(latest.ticket_id == Approval.ticket_id)
            .order_by(latest.revision.desc()).limit(1).correlate(Approval).scalar_subquery()
        )

    @staticmethod
    def _requests(*, owner: bool):
        return (
            select(Approval, StepRun, Job.id.label("job_id"))
            .join_from(Approval, StepRun).join_from(StepRun, JobAttempt).join_from(JobAttempt, Job)
            .where(
                Job.ticket_id == Approval.ticket_id,
                Approval.decision_maker == ("owner" if owner else "customer"),
                Approval.target_type == ("Ticket" if owner else "Quote"),
            )
        )

    @staticmethod
    def offered_quote_filter():
        return and_(
            Approval.target_id == Quote.id, Quote.status == "offered",
            or_(Quote.expires_at.is_(None), Quote.expires_at > func.statement_timestamp()),
        )

    def pending_quotes(self, customer_id: UUID, **page):
        query = (
            self._pending_requests(owner=False).add_columns(Quote)
            .join_from(Approval, Quote, Quote.id == self.current_quote_id())
            .where(CustomerProperty.customer_id == customer_id, self.offered_quote_filter())
        )
        return self._pending_page(query, **page)

    def pending_owner_reviews(self, owner_id: UUID, **page):
        active = select(BusinessOwner.id).where(BusinessOwner.id == owner_id, BusinessOwner.is_active).exists()
        query = self._pending_requests(owner=True).where(active, Approval.target_id == Approval.ticket_id)
        return self._pending_page(query, **page)

    @staticmethod
    def pending_filter():
        other = aliased(Approval)
        duplicate = select(other.id).where(
            other.ticket_id == Approval.ticket_id, other.decision_maker == Approval.decision_maker,
            other.target_type == Approval.target_type, other.target_id == Approval.target_id, other.id != Approval.id,
        ).exists()
        now = func.statement_timestamp()
        return and_(
            Approval.decision == "pending", Approval.requested_at <= now, ~duplicate,
            or_(Approval.expires_at.is_(None), Approval.expires_at > now),
        )

    @classmethod
    def _pending_requests(cls, *, owner: bool):
        latest = StateRepository.latest_id_for_ticket()
        return (
            cls._requests(owner=owner).add_columns(Ticket, State, *CustomerRepository.PROPERTY_COLUMNS)
            .join_from(Approval, Ticket).join_from(Ticket, CustomerProperty).join_from(CustomerProperty, Property)
            .join_from(Ticket, State, State.id == latest)
            .where(
                Ticket.execution_block.is_(None), State.data["ticket"]["status"].as_string() == "in_progress",
                cls.pending_filter(),
            )
        )

    def _pending_page(self, query, *, limit: int, offset: int, ticket_id: UUID | None = None):
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise ValueError("Invalid approval page")
        if ticket_id is not None:
            query = query.where(Approval.ticket_id == ticket_id)
        rows = self._session.execute(
            query.order_by(Approval.requested_at, Approval.id).offset(offset).limit(limit + 1)
        ).all()
        next_offset = offset + limit if len(rows) > limit else None
        rows = rows[:limit]
        if not rows:
            return [], None

        # Batch references for the page. A stale request must not hide the next page.
        outputs = {item.id: item for item in self._session.scalars(select(JobOutput).where(
            JobOutput.job_id.in_([row.job_id for row in rows]), JobOutput.type == "reference",
            JobOutput.key.in_((OWNER_APPROVAL_OUTPUT, "approval", "quote")),
        ))}
        pending = []
        for row in rows:
            try:
                self._check_identity(row.Ticket, row)
                self._check_current_request(row.Ticket, row, row.State, outputs)
            except (ApprovalConflict, ValidationError):
                # A stale request or invalid State cannot authorise a decision.
                continue
            pending.append(row)
        return pending, next_offset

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
            self._requests(owner=owner).where(
                Approval.ticket_id == ticket.id, Approval.target_id == (ticket.id if owner else quote_id),
            )
            .limit(2).with_for_update(of=Approval).execution_options(populate_existing=True)
        ).all()
        if len(rows) != 1 or rows[0].Approval.id != approval_id:
            raise ApprovalNotFound("Approval does not match the requested target")
        row = rows[0]
        self._check_identity(ticket, row)
        if row.Approval.decision == "pending":
            self._check_current_request(ticket, row, StateRepository(self._session).latest(ticket.id))
        return row.Approval

    @classmethod
    def _check_identity(cls, ticket: Ticket, row) -> None:
        run = row.StepRun
        if row.Approval.decision_maker == "owner":
            expected = cls.owner_approval_id(ticket, run.operation_key)
        else:
            expected = cls.quote_approval_id(ticket.id, run.operation_key)
        if expected != row.Approval.id or run.operation_key != f"{row.job_id}:{run.step_key}":
            raise ApprovalConflict("Approval request has changed")

    def _check_current_request(
        self, ticket: Ticket, row, state: State | None, outputs: dict[UUID, JobOutput] | None = None,
    ) -> None:
        if state is None or ticket.execution_block is not None:
            raise ApprovalConflict("Ticket is unavailable for a decision")
        progress = StateData.model_validate(state.data)
        run = row.StepRun
        job = next((item for item in progress.jobs if item.id == row.job_id), None)
        if (progress.ticket.id != ticket.id or progress.ticket.status != "in_progress"
                or job is None or job.status not in ("running", "waiting")):
            raise ApprovalConflict("Approval Job is no longer active")
        step = next((item for item in job.steps if item.key == run.step_key), None)
        if step is None or step.status != job.status:
            raise ApprovalConflict("Approval Step is no longer active")

        # A retry can publish the Approval created by an interrupted run of this Step.
        if step.step_run_id != run.id and run.status != "failed":
            raise ApprovalConflict("Approval does not match the active Step")
        self._check_references(progress, row.job_id, step, row.Approval, outputs)

    def _check_references(
        self, progress: StateData, job_id: UUID, step: StepProgress, request: Approval,
        outputs: dict[UUID, JobOutput] | None,
    ) -> None:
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

        if outputs is None:
            rows = self._session.scalars(select(JobOutput).where(
                JobOutput.job_id == job_id, JobOutput.type == "reference",
                JobOutput.id.in_([progress.outputs.get(name) for name in expected]),
            ))
            outputs = {row.id: row for row in rows}
        for name, reference in expected.items():
            output = outputs.get(progress.outputs.get(name))
            if output is None or output.job_id != job_id or output.key != name or output.value_json != reference:
                raise ApprovalConflict("Approval target is no longer selected")
            if name == key and output.produced_by_step_run_id != step.step_run_id:
                raise ApprovalConflict("Approval does not belong to the waiting Step")
