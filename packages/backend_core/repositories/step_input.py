"""Read the records selected by a Step's persisted execution context."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend_core.db.models import (
    Appointment, Approval, ContextItem, InputRequest, Job, JobAttempt,
    JobContextItem, JobOutput, Payment, Quote, StepRun,
)
from backend_core.schemas.state import JobProgress, StateData

from .claim import ClaimRepository, PendingWait


class StepInputRepository:
    """Load the records selected by one Step in the current session."""

    def __init__(self, session: Session):
        self._session = session
        self._claims = ClaimRepository(session)

    def context_items(self, context_id: UUID) -> tuple[ContextItem, ...]:
        """Use the pinned versions, including ones no longer active for new Jobs."""
        return tuple(self._session.scalars(
            select(ContextItem)
            .join(JobContextItem, JobContextItem.context_item_id == ContextItem.id)
            .where(JobContextItem.job_context_id == context_id)
        ))

    def output_reference(self, ticket_id: UUID, entity: str, record_id: UUID):
        """Allow only known relationships back to the current Ticket."""
        model = {"Quote": Quote, "Approval": Approval, "Appointment": Appointment}.get(entity)
        if model is not None:
            return self._session.scalar(select(model).where(model.id == record_id, model.ticket_id == ticket_id))
        if entity == "Payment":
            return self._session.scalar(
                select(Payment).join(Appointment, Appointment.id == Payment.appointment_id)
                .where(Payment.id == record_id, Appointment.ticket_id == ticket_id)
            )
        if entity == "InputRequest":
            return self._session.scalar(
                select(InputRequest).join(StepRun).join(JobAttempt).join(Job)
                .where(InputRequest.id == record_id, Job.ticket_id == ticket_id)
            )
        raise ValueError(f"Unsupported output reference: {entity}")

    def reserved_response(
        self, state: StateData, job: JobProgress, response_id: UUID, source: str,
    ) -> Approval | InputRequest:
        """Recheck the claimed response against the same wait rules used by discovery."""
        ticket_id = state.ticket.id
        step = next((s for s in job.steps if s.status == "running"), None)
        if step is None:
            raise ValueError("A reserved response requires a running Step")
        workflow = self._claims.load_workflows({job.workflow_id})[job.workflow_id]
        definition = next((s for s in workflow.steps if s.key == step.key), None)
        if definition is None or definition.type != source:
            raise ValueError("Response source does not match the resumed Step")
        run = select(StepRun.id).join(JobAttempt).join(Job).where(
            StepRun.status == "yielded", StepRun.step_key == step.key,
            Job.id == job.id, Job.ticket_id == ticket_id,
        )
        if source == "approval":
            # Follow the actual wait publication, even if an earlier run created the request.
            run = run.join_from(StepRun, JobOutput).where(
                JobOutput.id.in_(state.outputs.values()), JobOutput.type == "reference",
                JobOutput.value_json == {"entity": "Approval", "id": str(response_id)},
            )
        else:
            run = run.join_from(StepRun, InputRequest).where(InputRequest.id == response_id)
        run_id = self._session.scalar(run)
        if run_id is None:
            raise ValueError("Reserved response does not belong to the resumed Step")
        # Keep the same instance that wait_responses refreshes during verification.
        response = self._session.get(Approval if source == "approval" else InputRequest, response_id)
        outputs = list(self._session.scalars(
            select(JobOutput).join(Job).where(
                Job.ticket_id == ticket_id, JobOutput.id.in_(state.outputs.values()), JobOutput.type == "reference",
            )
        )) if state.outputs else []
        wait = PendingWait(definition, run_id, outputs)
        if response is None or self._claims.wait_responses({ticket_id: wait}).get(ticket_id) != response_id:
            raise ValueError("Reserved response is no longer valid")
        return response
