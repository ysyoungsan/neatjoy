"""One cooperative heartbeat per committed JobAttempt, including reconciliation."""

from collections.abc import Callable
from datetime import datetime
from threading import Event, Lock, Thread
from time import monotonic
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend_core.repositories.job_attempt import ClaimedJobAttempt, JobAttemptRepository
from backend_core.schemas.state import JobProgress
from backend_core.schemas.workflow import WorkflowDefinition
from handlers.registry import HandlerRegistry
from services.job_recovery import JobRecoveryService
from schemas import ReconciliationOwnership

if TYPE_CHECKING:
    from flows.job_flow import RoutingDecision


class LeaseRenewalError(RuntimeError):
    """Execution must stop because the heartbeat cannot confirm ownership."""


class LeaseRenewalService:
    """Manage one attempt's heartbeat, independently of its execution Session.

    The coordinator owns start/stop and must call stop in a finally block,
    even if start fails. Start only after the claim commits and without
    holding execution locks. Start waits for the first confirmed renewal.
    Check assert_healthy before new work/effects; inspect failure after stop
    and before finalisation. No heartbeat check replaces the database
    ownership checks at guarded writes. A healthy heartbeat does not imply
    handler progress, or cancel an in-flight external request on failure.

    Each renewal uses a fresh short transaction. Fail closed on any rejection
    or unconfirmed commit, rather than silently retrying or repairing ownership.
    The caller must use a session factory with bounded connection/pool/network
    waits. SQL timeouts bound individual statements, not the entire transaction.
    """

    def __init__(
        self,
        session_factory: Callable[[], Session],
        claim: ClaimedJobAttempt,
        *,
        lease_duration_seconds: int = 60,
        renewal_interval_seconds: int = 15,
        database_timeout_seconds: int = 5,
        lifecycle_timeout_seconds: int = 10,
        action_id: UUID | None = None,
        execution_block_id: UUID | None = None,
        step_run_id: UUID | None = None,
        determine_eligible_step: Callable[[WorkflowDefinition, JobProgress], "RoutingDecision"] | None = None,
        handler_registry: HandlerRegistry | None = None,
    ):
        for name, value in (
            ("lease_duration_seconds", lease_duration_seconds),
            ("renewal_interval_seconds", renewal_interval_seconds),
            ("database_timeout_seconds", database_timeout_seconds),
            ("lifecycle_timeout_seconds", lifecycle_timeout_seconds),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if renewal_interval_seconds + database_timeout_seconds >= lease_duration_seconds:
            raise ValueError("Lease duration must exceed renewal interval plus database timeout")

        self._session_factory = session_factory
        self._claim_args = dict(
            ticket_id=claim.state_data.ticket.id,
            job_id=claim.job_id,
            job_attempt_id=claim.job_attempt_id,
            lease_token=claim.lease_token,
            lease_duration_seconds=lease_duration_seconds,
        )
        # For reconciliation, State selects the original failed run, not
        # the authorised probe. The caller must retain the target IDs from
        # authorisation. A pure routing callback and the same registry are
        # required for each fresh inspection; neither may depend on a Session
        # from the execution thread. Keep registry registrations stable.
        self._purpose = claim.purpose
        self._determine_eligible_step = determine_eligible_step
        self._handlers = handler_registry
        if claim.purpose == "reconciliation":
            for name, value in (("action_id", action_id), ("execution_block_id", execution_block_id),
                                ("step_run_id", step_run_id)):
                if not isinstance(value, UUID):
                    raise TypeError(f"Reconciliation {name} must be a UUID")
            if not callable(determine_eligible_step):
                raise TypeError("Reconciliation requires determine_eligible_step")
            if not isinstance(handler_registry, HandlerRegistry):
                raise TypeError("Reconciliation requires a HandlerRegistry")
            self._claim_args.update(
                action_id=action_id, execution_block_id=execution_block_id,
                step_run_id=step_run_id, expected_state_version=claim.state_version,
            )
        elif claim.purpose != "execution":
            raise ValueError("Unsupported JobAttempt purpose")
        elif any(value is not None for value in (action_id, execution_block_id, step_run_id,
                                                  determine_eligible_step, handler_registry)):
            raise ValueError("Reconciliation arguments are not allowed for normal execution")
        self._duration = lease_duration_seconds
        self._interval = renewal_interval_seconds
        self._db_timeout = f"{database_timeout_seconds * 1000}ms"
        self._lifecycle_timeout = lifecycle_timeout_seconds

        self._lock = Lock()
        self._stop = Event()
        self._ready = Event()
        self._failed = Event()
        self._thread: Thread | None = None
        self._failure: str | None = None
        self._confirmed_expiry: datetime | None = None
        self._safe_until: float | None = None

    @property
    def failure(self) -> str | None:
        """First failure, retained even after shutdown or a late DB response."""
        with self._lock:
            return self._failure

    @property
    def last_confirmed_expiry(self) -> datetime | None:
        """Last committed expiry for diagnostics, not an ownership guarantee."""
        with self._lock:
            return self._confirmed_expiry

    def wait_for_failure(self, timeout: float | None = None) -> bool:
        """Allow the coordinator to wait for the cooperative failure signal."""
        return self._failed.wait(timeout)

    def start(self) -> None:
        """Start once and wait for a committed initial renewal or fail closed."""
        if self._thread is not None or self._stop.is_set():
            raise RuntimeError("LeaseRenewalService cannot be restarted")
        self._thread = Thread(
            target=self._run,
            name=f"lease-renewal-{self._claim_args['job_attempt_id']}",
            daemon=True,
        )
        try:
            self._thread.start()
        except Exception as exc:
            self._thread = None
            with self._lock:
                self._fail_locked(f"Lease renewal thread could not start ({type(exc).__name__})")
            raise LeaseRenewalError(self.failure) from None
        if not self._ready.wait(self._lifecycle_timeout):
            with self._lock:
                self._fail_locked("Initial lease renewal timed out")
        self.assert_healthy()

    def assert_healthy(self) -> None:
        """Raise unless the heartbeat has a still-current confirmed renewal.

        The local monotonic bound is conservative: it starts before the DB
        transaction, not after commit. It is an additional fail-closed guard
        against stalled renewal, not a substitute for checking the DB lease.
        """
        with self._lock:
            if not self._stop.is_set() and self._safe_until is not None:
                if monotonic() >= self._safe_until:
                    self._fail_locked("Confirmed lease safety window has elapsed")
            if self._failure is not None:
                raise LeaseRenewalError(self._failure)
            if self._stop.is_set() or self._safe_until is None:
                raise LeaseRenewalError("Lease renewal is not active and confirmed")

    def stop(self) -> None:
        """Stop scheduling and join before finalising the attempt normally.

        A failed join is not successful shutdown. Preserve the failure and
        refuse further execution. The caller may call stop again to join a
        late thread; a running database operation cannot be cancelled by Event.
        """
        with self._lock:
            self._stop.set()
            self._ready.set()
        if self._thread is not None:
            self._thread.join(self._lifecycle_timeout)
            if self._thread.is_alive():
                with self._lock:
                    self._fail_locked("Lease renewal thread did not stop before timeout")
                raise LeaseRenewalError(self.failure)

    def _fail_locked(self, message: str) -> None:
        # Called with _lock held. The first failure is authoritative locally.
        if self._failure is None:
            self._failure = message
        self._stop.set()
        self._failed.set()
        self._ready.set()

    def _configure_transaction(self, session: Session) -> None:
        session.execute(
            text("SELECT set_config('lock_timeout', :timeout, true), "
                 "set_config('statement_timeout', :timeout, true)"),
            {"timeout": self._db_timeout},
        )

    def _recovery_service(self, session: Session) -> JobRecoveryService:
        return JobRecoveryService(
            session, self._determine_eligible_step, handler_registry=self._handlers,
        )

    def verify_reconciliation_ownership(
        self, *, handler_registry: HandlerRegistry,
    ) -> ReconciliationOwnership:
        """Verify this active probe in a fresh short transaction.

        Called from the execution thread before and after invoking the probe.
        Use the exact same registry, scope and routing callback as renewal.
        Never return a snapshot until the transaction and Session have closed
        successfully and the heartbeat is still healthy. Any unconfirmed read
        fails closed, including a failed commit/close. This is not a new lease
        renewal, evidence verification or authorisation of normal execution.
        """
        if self._purpose != "reconciliation":
            raise ValueError("Reconciliation verification requires a reconciliation claim")
        if handler_registry is not self._handlers:
            raise ValueError("Reconciliation execution requires the same HandlerRegistry as renewal")
        self.assert_healthy()
        args = {key: value for key, value in self._claim_args.items()
                if key != "lease_duration_seconds"}
        try:
            with self._session_factory() as session, session.begin():
                self.assert_healthy()
                self._configure_transaction(session)
                self.assert_healthy()
                ownership = self._recovery_service(session).verify_reconciliation_ownership(**args)
            self.assert_healthy()
        except Exception as exc:
            # Do not expose SQL parameters, lease tokens or provider data.
            # Retain the first failure and stop future renewal on rejection.
            with self._lock:
                self._fail_locked(f"Reconciliation ownership could not be confirmed ({type(exc).__name__})")
            raise LeaseRenewalError(self.failure) from None
        return ownership

    def _renew_once(self) -> datetime | None:
        with self._session_factory() as session, session.begin():
            # Stop may have been requested while acquiring a connection.
            if self._stop.is_set():
                return None
            self._configure_transaction(session)
            # The timeout setup itself may have waited for a connection.
            if self._stop.is_set():
                return None
            if self._purpose == "reconciliation":
                expires_at = self._recovery_service(session).renew_reconciliation_lease(**self._claim_args)
            else:
                expires_at = JobAttemptRepository(session).renew_lease(**self._claim_args)
        # Reaching this point means commit AND session cleanup succeeded.
        return expires_at

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                started = monotonic()
                with self._lock:
                    if self._safe_until is not None and started >= self._safe_until:
                        self._fail_locked("Confirmed lease safety window has elapsed")
                        return
                expires_at = self._renew_once()
                with self._lock:
                    # Do not revive a failed/stopped service on a late commit.
                    if self._stop.is_set():
                        return
                    if expires_at is None:
                        self._fail_locked("Lease renewal did not return a confirmed expiry")
                        return
                    finished = monotonic()
                    deadline = started + self._duration
                    if finished >= deadline or (
                        self._safe_until is not None and finished >= self._safe_until
                    ):
                        self._fail_locked("Lease renewal exceeded its safety window")
                        return
                    self._safe_until = deadline
                    self._confirmed_expiry = expires_at
                    self._ready.set()
                # Schedule relative to renewal start so DB latency does not
                # silently extend the intended interval.
                self._stop.wait(max(0.0, started + self._interval - monotonic()))
        except Exception as exc:
            # Do not expose SQL parameters, tokens or provider data in errors.
            # An unconfirmed renewal is not proof that the attempt failed.
            with self._lock:
                self._fail_locked(f"Lease renewal could not be confirmed ({type(exc).__name__})")
        finally:
            with self._lock:
                if not self._stop.is_set():
                    self._fail_locked("Lease renewal thread exited unexpectedly")
                self._ready.set()
