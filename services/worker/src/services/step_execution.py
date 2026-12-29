"""Commit Step start and result on either side of a handler call."""

from collections.abc import Callable

from sqlalchemy.orm import Session

from backend_core.repositories.claim import ClaimRules
from backend_core.repositories.job_attempt import ClaimedJobAttempt, JobAttemptRepository
from backend_core.repositories.step_run import FinalisedStepRun, StepRunRepository
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.reconciliation import RECONCILIATION_STEP, RECONCILIATION_TYPE
from backend_core.schemas.state import JobProgress
from backend_core.schemas.workflow import StepDefinition, WorkflowDefinition
from executors.step_executor import StepExecutor
from schemas import StepExecutionContext, StepIdentity
from services.reconciliation import ReconciliationService


class StepExecutionService:
    """Execute under one committed claim. The manager owns the heartbeat."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        claim: ClaimedJobAttempt,
        executor: StepExecutor,
        *,
        assert_healthy: Callable[[], None],
        reconciliation: ReconciliationService | None = None,
    ):
        self._session_factory = session_factory
        self._claim = claim
        self._executor = executor
        self._assert_healthy = assert_healthy
        self._reconciliation = reconciliation

    @staticmethod
    def _ready_step(workflow: WorkflowDefinition, job: JobProgress) -> str | None:
        step = ClaimRules.entry_step(workflow, job)
        return step.key if step is not None else None

    def load_job(self) -> tuple[WorkflowDefinition, JobProgress, int]:
        self._assert_healthy()
        with self._session_factory() as session, session.begin():
            return JobAttemptRepository(session).load_execution(self._claim)

    def execute(self, step: StepDefinition, state_version: int) -> FinalisedStepRun:
        """Return only after the result, output selections and snapshot commit."""
        claim = self._claim
        ownership = dict(
            ticket_id=claim.state_data.ticket.id,
            job_id=claim.job_id,
            job_attempt_id=claim.job_attempt_id,
            lease_token=claim.lease_token,
        )
        self._assert_healthy()
        with self._session_factory() as session, session.begin():
            started = StepRunRepository(session).start_step_run(
                **ownership,
                expected_state_version=state_version,
                step=step,
                select_ready_step=self._ready_step,
            )

        # No execution transaction is open while the handler runs. Only the
        # first Step of a resumed wait can consume the reserved response.
        context = StepExecutionContext(
            state_data=started.state_data,
            state_version=started.state_version,
            identity=StepIdentity(
                ticket_id=started.state_data.ticket.id,
                job_id=claim.job_id,
                job_attempt_id=claim.job_attempt_id,
                step_run_id=started.step_run_id,
                step_key=step.key,
                operation_key=started.operation_key,
            ),
            lease_token=claim.lease_token,
            wait_response_id=claim.wait_response_id if state_version == claim.state_version else None,
        )
        self._assert_healthy()
        if context.state_data.ticket.type == RECONCILIATION_TYPE:
            if (self._reconciliation is None or step.handler != RECONCILIATION_STEP
                    or step.key != RECONCILIATION_STEP):
                raise ValueError("Investigation requires an internal reconciliation Ticket")
            return self._reconciliation.execute(context, started.step_run_id, self._assert_healthy)
        try:
            result = self._executor.execute(step, context)
        except Exception:
            # An exception cannot prove whether an external effect occurred.
            # Leave the committed running Step for inspection. Keep provider
            # details out of CrewAI events and logs.
            raise RuntimeError("Step execution ended without a verified result") from None

        error = None
        if result.status == "failed":
            error = ErrorData(code="handler_failed", message="Step handler reported failure.")

        self._assert_healthy()
        with self._session_factory() as session, session.begin():
            return StepRunRepository(session).finalise_step_run(
                **ownership,
                expected_state_version=started.state_version,
                step_run_id=started.step_run_id,
                result=result,
                error=error,
                resolve_transition=WorkflowDefinition.resolve_transition,
            )
