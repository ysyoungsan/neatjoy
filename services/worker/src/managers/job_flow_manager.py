"""Coordinate one normal JobAttempt from claim through confirmed release."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend_core.repositories.claim import VerifyReconciliation
from backend_core.repositories.job_attempt import ClaimedJobAttempt, JobAttemptRepository
from backend_core.repositories.job_discovery import JobDiscoveryPage, JobDiscoveryRepository, TicketCandidate
from backend_core.repositories.reconciliation import ReconciliationRepository
from backend_core.schemas.errors import ErrorData
from backend_core.schemas.workflow import InputSource
from config import WorkerConfig
from executors.step_executor import InputResolver, StepExecutor
from handlers.registry import HandlerRegistry
from schemas import JobResult
from services.lease_renewal import LeaseRenewalError, LeaseRenewalService
from services.reconciliation import ReconciliationService
from services.step_execution import StepExecutionService


class JobClaimRejected(ValueError):
    """A discovered candidate failed the locked claim checks before execution."""


class JobAttemptCommitError(RuntimeError):
    """Retain ownership for investigation without printing the lease token."""

    def __init__(self, phase: str, job_attempt_id: UUID, lease_token: UUID):
        super().__init__(f"Unconfirmed {phase} commit for JobAttempt {job_attempt_id}")
        self.job_attempt_id = job_attempt_id
        self.lease_token = lease_token


class JobFlowManager:
    """Discover normal work and run individual candidates under fresh ownership."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        handlers: HandlerRegistry,
        *,
        worker_id: str,
        config: WorkerConfig | None = None,
        input_resolvers: Mapping[InputSource, InputResolver] | None = None,
        verify_reconciliation: VerifyReconciliation | None = None,
    ):
        self.session_factory = session_factory
        self._worker_id = worker_id
        self._config = config if config is not None else WorkerConfig.from_env(require_openai_key=False)
        self.messaging = self._config.messaging
        self._handlers = handlers
        self._executor = StepExecutor(handlers, input_resolvers)
        self.verify_reconciliation = verify_reconciliation or ReconciliationRepository.verify_saved
        self._reconciliation = ReconciliationService(
            session_factory, handlers, self._executor, self._config.recovery_budget,
        )

    @contextmanager
    def discovery(self) -> Iterator[JobDiscoveryRepository]:
        """Apply the same snapshot and local handler checks to polling and continuation."""
        with self.session_factory() as session, session.begin():
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            yield JobDiscoveryRepository(
                session,
                supports_step=self._executor.supports_step,
                supports_investigation=self._handlers.supports_investigation,
                supports_retry=self._handlers.supports_retry,
                verify_reconciliation=self.verify_reconciliation,
            )

    def discover_jobs(self, *, limit: int, after_ticket_id: UUID | None = None) -> JobDiscoveryPage:
        """Return a consistent page of candidates for subsequent run_job(**candidate) calls."""
        with self.discovery() as repository:
            return repository.discover_jobs(limit=limit, after_ticket_id=after_ticket_id)

    def discover_ticket(self, ticket_id: UUID) -> TicketCandidate | None:
        with self.discovery() as repository:
            return repository.discover_ticket(ticket_id)

    def run_job(
        self,
        *,
        ticket_id: UUID,
        job_id: UUID,
        expected_state_version: int,
        expected_previous_attempt_id: UUID | None = None,
        wait_response_id: UUID | None = None,
    ) -> JobResult:
        """Return a committed result, or recovery_required with the Attempt left open.

        A rejected claim, lost lease or uncertain execution raises. Never
        convert an exception into a definitive failure or retry it here.
        """
        # Load the Flow runtime only for runnable work, before acquiring ownership.
        from flows.job_flow import JobFlow

        attempt_id, token = uuid4(), uuid4()
        with self._transaction("claim", attempt_id, token) as session:
            claim = JobAttemptRepository(
                session,
                messaging=self.messaging,
                supports_retry=self._handlers.supports_retry,
                verify_reconciliation=self.verify_reconciliation,
            ).claim_job(
                ticket_id=ticket_id, job_id=job_id, job_attempt_id=attempt_id,
                lease_token=token, worker_id=self._worker_id,
                expected_state_version=expected_state_version,
                expected_previous_attempt_id=expected_previous_attempt_id,
                wait_response_id=wait_response_id,
                lease_duration_seconds=self._config.lease_duration_seconds,
            )

        with self._execution(claim) as execution:
            result = JobFlow(execution=execution).kickoff()
        if not isinstance(result, JobResult) or result.job.id != claim.job_id:
            raise ValueError("Expected a JobResult for the claimed Job")
        if result.status == "recovery_required":
            return result

        error = None
        if result.status == "failed":
            error = ErrorData(code="step_failed", message="A Step reported failure.")
        with self._transaction("finalisation", attempt_id, token) as session:
            ended = JobAttemptRepository(session).finalise_attempt(
                ticket_id=ticket_id, job_id=job_id, job_attempt_id=attempt_id,
                lease_token=token, expected_state_version=result.state_version, error=error,
            )
            expected = "yielded" if result.status == "waiting" else result.status
            if ended.status != expected:
                raise ValueError("JobResult conflicts with persisted Job progress")
        return result

    @contextmanager
    def _execution(self, claim: ClaimedJobAttempt) -> Iterator[StepExecutionService]:
        heartbeat = LeaseRenewalService(self.session_factory, claim, config=self._config)
        try:
            # start() waits for a confirmed renewal in an independent session.
            heartbeat.start()
            yield StepExecutionService(
                self.session_factory, claim, self._executor, assert_healthy=heartbeat.assert_healthy,
                reconciliation=self._reconciliation,
            )
            heartbeat.assert_healthy()
        finally:
            heartbeat.stop()
        # A renewal in flight at shutdown can still fail while stop() joins it.
        if heartbeat.failure is not None:
            raise LeaseRenewalError(heartbeat.failure)

    @contextmanager
    def _transaction(self, phase: str, attempt_id: UUID, token: UUID) -> Iterator[Session]:
        """Separate ordinary repository rejections from an uncertain commit or close."""
        staged = False
        try:
            with self.session_factory() as session, session.begin():
                yield session
                staged = True
        except Exception as error:
            if staged:
                raise JobAttemptCommitError(phase, attempt_id, token) from None
            if phase == "claim" and isinstance(error, ValueError):
                raise JobClaimRejected(str(error)) from error
            raise
