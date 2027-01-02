"""Run the eligible Jobs of one Ticket using fresh, committed progress."""

from collections.abc import Callable
from uuid import UUID

from crewai.flow.flow import Flow, start

from backend_core.schemas.workflow import StepType
from managers.job_flow_manager import JobClaimRejected, JobFlowManager
from schemas import TicketResult


class TicketFlow(Flow):
    """One pass over an existing Ticket. Each Job has its own claim and lease."""

    def __init__(
        self, ticket_id: UUID, manager: JobFlowManager, *, should_stop: Callable[[], bool] | None = None,
        expected_wait: tuple[StepType, UUID] | None = None,
    ):
        super().__init__()
        self._ticket_id = ticket_id
        self._manager = manager
        self._should_stop = should_stop
        self._expected_wait = expected_wait

    @start()
    def run_ticket(self) -> TicketResult:
        ticket_id = self._ticket_id
        completed: set[UUID] = set()
        last_version = 0
        while True:
            # Discovery closes its read transaction before any Job is claimed.
            candidate = self._manager.discover_ticket(ticket_id)
            if candidate is None:
                return TicketResult(ticket_id=ticket_id, disposition="no_work")
            if candidate.ticket_id != ticket_id:
                raise ValueError("Unexpected Ticket in discovery result")
            # A response can resume only its own wait. Successor Jobs run normally.
            if not completed and self._expected_wait is not None:
                response_id = candidate.job["wait_response_id"] if candidate.job else None
                if (candidate.wait_type, response_id) != self._expected_wait:
                    return TicketResult(ticket_id=ticket_id, disposition="no_work")
            version = candidate.expected_state_version
            if candidate.action == "initialise" and not completed:
                return TicketResult(ticket_id=ticket_id, disposition="initialise")
            if version is None or version < last_version:
                raise ValueError("Missing or stale Ticket State")
            if candidate.action == "finalise":
                return TicketResult(
                    ticket_id=ticket_id, disposition="finalise",
                    state_version=version, closure_reason=candidate.closure_reason,
                )

            job = candidate.job
            if (candidate.action != "execute" or job is None or job["ticket_id"] != ticket_id
                    or job["expected_state_version"] != version
                    or job["job_id"] in completed):
                raise ValueError("Invalid or repeated Job candidate")
            if self._should_stop is not None and self._should_stop():
                return TicketResult(ticket_id=ticket_id, disposition="no_work")
            try:
                result = self._manager.run_job(**job)
            except JobClaimRejected:
                # Another Worker may have taken ownership since discovery.
                return TicketResult(ticket_id=ticket_id, disposition="no_work")

            if result.job.id != job["job_id"] or result.state_version < version:
                raise ValueError("Unexpected Job result")
            if result.status != "completed":
                return TicketResult(
                    ticket_id=ticket_id, disposition=result.status, state_version=result.state_version,
                )
            if result.state_version == version:
                raise ValueError("Job completion did not advance State")
            if result.job.outcome == "declined":
                return TicketResult(
                    ticket_id=ticket_id, disposition="finalise", state_version=result.state_version,
                    closure_reason="declined",
                )
            if result.job.outcome is not None:
                raise ValueError("Unknown completed Job outcome")

            # run_job returns completed only after the Attempt release commits.
            # Re-read the Ticket before starting a successor or requesting closure.
            completed.add(result.job.id)
            last_version = result.state_version
