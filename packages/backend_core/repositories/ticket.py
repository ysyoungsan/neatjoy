"""Ticket persistence. The caller owns the transaction and every commit."""

from collections.abc import Callable
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend_core.db.models.customer_property import CustomerProperty
from backend_core.db.models.job import Job
from backend_core.db.models.state import State
from backend_core.db.models.ticket import Ticket
from backend_core.db.models.ticket_type import TicketType
from backend_core.schemas.state import JobProgress, StateData, StepProgress, TicketProgress
from backend_core.schemas.statuses import TicketClosureReason
from backend_core.schemas.ticket import JobPlan, TicketRequest

from .claim import ClaimRepository, ClaimRules, VerifyReconciliation
from .customer import CustomerRepository
from .state import StateRepository


class InactiveTicketType(LookupError):
    """A request cannot be accepted until its Ticket type is configured."""


class TicketRepository:
    def __init__(self, session: Session, *, verify_reconciliation: VerifyReconciliation | None = None):
        self._session = session
        self._claims = ClaimRepository(session)
        self._states = StateRepository(session)
        self._verify_reconciliation = verify_reconciliation

    @staticmethod
    def automatic_closure(progress: StateData) -> TicketClosureReason | None:
        """Only a successful sequence or a terminal decline can close automatically."""
        if progress.ticket.status != "in_progress":
            return None
        for index, job in enumerate(progress.jobs):
            if job.status != "completed":
                return None
            if job.outcome == "declined":
                if any(later.status != "idle" for later in progress.jobs[index + 1:]):
                    raise ValueError("Jobs executed after a decline")
                return "declined"
            if job.outcome is not None:
                raise ValueError("Unknown Job outcome")
        return "completed"

    def _require_transaction(self) -> None:
        if not self._session.in_transaction():
            raise RuntimeError("An active transaction is required")

    @staticmethod
    def _customer_statuses(customer_id: UUID):
        """Include confirmed requests even before the Worker creates their first State."""
        return (
            CustomerRepository.ticket_properties(customer_id)
            .add_columns(
                Ticket.id.label("ticket_id"), Ticket.created_at.label("submitted_at"), TicketType.key.label("type_key"),
                State.created_at.label("state_at"), State.data["ticket"].label("progress"),
            )
            .join_from(Ticket, TicketType, TicketType.id == Ticket.ticket_type_id)
            .join_from(Ticket, State, State.id == StateRepository.latest_id_for_ticket(), isouter=True)
        )

    def customer_status(self, ticket_id: UUID, *, customer_id: UUID):
        query = self._customer_statuses(customer_id).where(Ticket.id == ticket_id)
        row = self._session.execute(query).one_or_none()
        if row is None:
            raise PermissionError("Ticket access required")
        return row

    def booking_statuses(
        self, *, customer_id: UUID, ticket_type_key: str, conversation_id: UUID | None, limit: int, offset: int,
    ):
        query = self._customer_statuses(customer_id).where(TicketType.key == ticket_type_key)
        if conversation_id is not None:
            query = query.where(Ticket.origin_conversation_id == conversation_id)
        query = query.order_by(Ticket.created_at.desc(), Ticket.id.desc())
        return CustomerRepository(self._session).history_page(query, limit=limit, offset=offset)

    def request_data(self, request_key: str, *, customer_property_id: UUID | None = None) -> dict | None:
        """Read the original request before rebuilding a replay with server-selected values."""
        self._require_transaction()
        query = select(Ticket.request_json).where(Ticket.request_key == request_key)
        if customer_property_id is not None:
            query = query.where(Ticket.customer_property_id == customer_property_id)
        return self._session.scalar(query)

    def confirmed_booking_id(self, request_key: str, *, conversation_id: UUID, customer_id: UUID) -> UUID | None:
        """A retry can outlive the submitted draft. Recheck the original property owner."""
        self._require_transaction()
        return self._session.scalar(
            select(Ticket.id)
            .join(CustomerProperty, CustomerProperty.id == Ticket.customer_property_id)
            .where(
                Ticket.request_key == request_key, Ticket.origin_conversation_id == conversation_id,
                CustomerProperty.customer_id == customer_id,
            )
        )

    def find_request(self, request: TicketRequest) -> Ticket | None:
        """Only return a replay of the same request, including all target references."""
        self._require_transaction()
        row = self._session.execute(
            select(
                Ticket,
                TicketType.key.label("ticket_type_key"),
                (Ticket.request_json == request.request_json).label("same_request"),
            )
            .join(TicketType, TicketType.id == Ticket.ticket_type_id)
            .where(Ticket.request_key == request.request_key)
            .execution_options(populate_existing=True)
        ).one_or_none()
        if row is None:
            return None
        references = request.model_dump(exclude={"request_key", "request_json", "ticket_type_key"})
        if (row.ticket_type_key != request.ticket_type_key or not row.same_request
                or any(getattr(row.Ticket, name) != value for name, value in references.items())):
            raise ValueError("Request key already used for a different Ticket request")
        return row.Ticket

    def active_type_id(self, key: str) -> UUID:
        self._require_transaction()
        type_id = self._session.scalar(
            select(TicketType.id).where(TicketType.key == key, TicketType.is_active).with_for_update(read=True)
        )
        if type_id is None:
            raise InactiveTicketType("Active TicketType not found")
        return type_id

    def insert_ticket(self, request: TicketRequest, ticket_type_id: UUID) -> Ticket:
        self._require_transaction()
        ticket = self._session.scalar(
            insert(Ticket)
            .values(ticket_type_id=ticket_type_id, **request.model_dump(exclude={"ticket_type_key"}))
            .on_conflict_do_nothing(index_elements=[Ticket.request_key])
            .returning(Ticket)
        )
        if ticket is None:
            # A concurrent insert won. Compare its committed request in a new statement.
            ticket = self.find_request(request)
            if ticket is None:
                raise RuntimeError("Concurrent Ticket creation requires a fresh transaction")
        return ticket

    def _lock_ticket(self, ticket_id: UUID) -> TicketType:
        self._require_transaction()
        row = self._session.execute(
            select(
                TicketType,
                Ticket.execution_block.is_not(None).label("is_blocked"),
            )
            .join_from(Ticket, TicketType, TicketType.id == Ticket.ticket_type_id)
            .where(Ticket.id == ticket_id)
            .with_for_update(of=Ticket)
            .execution_options(populate_existing=True)
        ).one_or_none()
        if row is None:
            raise LookupError("Ticket not found")
        if row.is_blocked:
            raise ValueError("Ticket execution is blocked")
        return row.TicketType

    def _jobs(self, ticket_id: UUID) -> dict[UUID, UUID]:
        rows = self._session.execute(
            select(Job.id, Job.workflow_id).where(Job.ticket_id == ticket_id)
        )
        return {row.id: row.workflow_id for row in rows}

    @staticmethod
    def _validate_state(state: State, type_key: str, jobs: dict[UUID, UUID]) -> StateData:
        progress = StateData.model_validate(state.data)
        if progress.ticket.id != state.ticket_id or progress.ticket.type != type_key:
            raise ValueError("State Ticket mismatch")
        if jobs != {job.id: job.workflow_id for job in progress.jobs}:
            raise ValueError("Persisted Jobs do not match State")
        if progress.ticket.status == "open":
            if state.version != 1:
                raise ValueError("An open Ticket requires version 1")
            progress.require_initial()
        return progress

    def current_job_progress(self, ticket_id: UUID, job_id: UUID) -> StateData:
        """Validate the latest progress after the caller locks the source Ticket."""
        self._require_transaction()
        state = self._states.latest(ticket_id)
        if state is None:
            raise LookupError("State not found")
        type_key = self._session.scalar(
            select(TicketType.key).join_from(Ticket, TicketType, TicketType.id == Ticket.ticket_type_id)
            .where(Ticket.id == ticket_id)
        )
        progress = self._validate_state(state, type_key, self._jobs(ticket_id))
        index = next((i for i, job in enumerate(progress.jobs) if job.id == job_id), None)
        if index is None:
            raise ValueError("Job does not belong to this Ticket")
        ClaimRules.check_job_order(progress, index, state.version)
        return progress

    def initialise_ticket(self, ticket_id: UUID) -> State:
        """Create the ordered plan exactly once. A replay returns current progress."""
        ticket_type = self._lock_ticket(ticket_id)
        state = self._states.latest(ticket_id)
        jobs = self._jobs(ticket_id)
        if state is not None:
            self._validate_state(state, ticket_type.key, jobs)
            return state
        if jobs:
            raise ValueError("Persisted Jobs exist without State")

        plan = JobPlan.model_validate(ticket_type.job_plan)
        workflows = self._claims.load_workflows({job.workflow_id for job in plan.jobs})
        records = [
            Job(id=uuid4(), ticket_id=ticket_id, workflow_id=item.workflow_id,
                name=item.name, creation_key=f"plan:{index}")
            for index, item in enumerate(plan.jobs)
        ]
        progress = StateData(
            ticket=TicketProgress(id=ticket_id, type=ticket_type.key, status="open"),
            jobs=[
                JobProgress(
                    id=job.id, workflow_id=job.workflow_id, status="idle",
                    steps=[StepProgress(key=step.key, status="idle") for step in workflows[job.workflow_id].steps],
                )
                for job in records
            ],
        )
        self._session.add_all(records)
        state = self._states.stage_initial(progress)
        self._session.flush()
        return state

    def finalise_ticket(
        self, ticket_id: UUID, *, expected_state_version: int, closure_reason: TicketClosureReason,
        verify_decision: Callable[[Session, UUID, TicketClosureReason], bool] | None = None,
    ) -> State:
        """Append closure once, after checking persisted evidence under the Ticket lock.

        Cancellation and inability to complete require a trusted backend decision
        verified in this transaction. A failed Job alone never authorises closure.
        """
        ticket_type = self._lock_ticket(ticket_id)
        state = self._states.latest(ticket_id)
        if state is None:
            raise LookupError("State not found")
        progress = self._validate_state(state, ticket_type.key, self._jobs(ticket_id))
        if progress.ticket.status == "closed":
            if progress.ticket.closure_reason != closure_reason:
                raise ValueError("Ticket already closed with a different reason")
            return state
        if type(expected_state_version) is not int or expected_state_version != state.version:
            raise ValueError("State version mismatch")

        reason = self.automatic_closure(progress)
        if reason is None:
            if closure_reason not in ("cancelled", "unable_to_complete"):
                raise ValueError("Ticket has no confirmed terminal outcome")
            if progress.ticket.status == "open" and closure_reason != "cancelled":
                raise ValueError("Only cancellation can close an open Ticket")
            if verify_decision is None or verify_decision(self._session, ticket_id, closure_reason) is not True:
                raise ValueError("Explicit Ticket closure requires a verified decision")
        elif closure_reason != reason:
            raise ValueError("Closure reason conflicts with saved outcome")

        may_advance = True
        for job in progress.jobs:
            if job.status == "running" or (not may_advance and job.status != "idle"):
                raise ValueError("Unresolved or out-of-order Job progress")
            may_advance = may_advance and job.status == "completed" and job.outcome is None
        workflows = self._claims.load_workflows({job.workflow_id for job in progress.jobs})
        entries = {j.id: ClaimRules.entry_step(workflows[j.workflow_id], j, closing=True) for j in progress.jobs}
        attempts = self._claims.lock_attempts(progress)
        ClaimRules.check_attempts(progress, None, attempts)
        runs, outputs = self._claims.lock_runs_and_outputs(progress)
        self._claims.check_history(
            progress, workflows, attempts, runs, outputs, entries,
            self._session.scalar(select(func.clock_timestamp())), None, self._verify_reconciliation,
        )
        progress.ticket.status = "closed"
        progress.ticket.closure_reason = closure_reason
        closed = self._states.stage_next(state, progress)
        self._session.flush()
        return closed
