"""Run queued Tickets promptly and sweep for missed work and recovery."""

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from threading import Event, Thread
from time import monotonic
from uuid import UUID

from backend_core.database import CONNECT_TIMEOUT_SECONDS
from backend_core.repositories.pgmq import QueueDelivery
from backend_core.repositories.recovery import RecoveryCandidate, RecoveryDiscoveryPage
from backend_core.schemas.queue_message import ApprovalDecided, InputResponded
from backend_core.schemas.workflow import StepType
from config import WorkerConfig
from managers.job_flow_manager import JobAttemptCommitError
from managers.ticket_flow_manager import TicketFlowManager
from services.execution_queue import ExecutionQueue
from services.job_recovery import JobRecoveryService


logger = logging.getLogger(__name__)


class Worker:
    def __init__(
        self, manager: TicketFlowManager, config: WorkerConfig,
        *, recovery: Callable[[], AbstractContextManager[JobRecoveryService]], queue: ExecutionQueue,
    ):
        self._manager = manager
        self._recovery = recovery
        self._queue = queue
        self._config = config
        self._stop = Event()
        self._wake = Event()

    def stop(self) -> None:
        """Wake an idle Worker or drain the current Job before taking more work."""
        self._stop.set()
        self._wake.set()

    def run(self) -> None:
        """Notifications trigger targeted reads without postponing periodic sweeps."""
        if self._stop.is_set():
            return
        listener = Thread(
            target=self._queue.listen, kwargs={"wake": self._wake, "stop": self._stop},
            name="ticket-ready-listener", daemon=True,
        )
        listener.start()
        try:
            # LISTEN signals once subscribed. Keep polling even if it cannot connect.
            self._wake.wait(min(CONNECT_TIMEOUT_SECONDS, self._config.poll_interval_seconds))
            next_sweep = 0
            while not self._stop.is_set():
                self._wake.clear()
                if monotonic() >= next_sweep:
                    self.poll_once()
                    next_sweep = monotonic() + self._config.poll_interval_seconds
                else:
                    self._drain_queue(next_sweep)
                if not self._stop.is_set():
                    self._wake.wait(max(0, next_sweep - monotonic()))
        finally:
            self.stop()
            listener.join()

    def poll_once(self) -> bool:
        """Commit repairs first, then check queued work and any remaining eligible Tickets."""
        recovered = self._poll_pages("Recovery", self._discover_recovery, self._recover)
        consumed = self._drain_queue(monotonic() + self._config.poll_interval_seconds)
        executed = self._poll_pages(
            "Ticket", self._manager.discover_tickets, lambda candidate: self._run_ticket(candidate.ticket_id),
        )
        return recovered and consumed and executed

    def _drain_queue(self, deadline: float) -> bool:
        success = True
        while not self._stop.is_set():
            try:
                deliveries = self._queue.read()
            except Exception as error:
                logger.error("Execution queue read failed (%s)", type(error).__name__)
                return False
            if not deliveries:
                break
            for delivery in deliveries:
                if self._stop.is_set():
                    return success
                if not self._process_delivery(delivery):
                    success = False
            # A busy queue must still give recovery and delayed retries a turn.
            if monotonic() >= deadline:
                self._wake.set()
                break
        return success

    def _process_delivery(self, delivery: QueueDelivery) -> bool:
        message = delivery.message
        if message is None:
            logger.warning("Invalid execution message %s", delivery.message_id)
        else:
            expected_wait = None
            if isinstance(message, ApprovalDecided):
                expected_wait = ("approval", message.approval_id)
            elif isinstance(message, InputResponded):
                expected_wait = ("input_request", message.input_request_id)
            if not self._run_ticket(message.ticket_id, expected_wait=expected_wait):
                return False
        try:
            self._queue.acknowledge(delivery)
        except Exception as error:
            logger.error("Execution message %s acknowledgement failed (%s)", delivery.message_id, type(error).__name__)
            return False
        return True

    def _poll_pages(self, name: str, discover: Callable, process: Callable) -> bool:
        cursor = None
        success = True
        while not self._stop.is_set():
            try:
                page = discover(limit=self._config.poll_batch_size, after_ticket_id=cursor)
            except Exception as error:
                # Driver errors can include credentials and SQL parameters.
                logger.error("%s discovery failed (%s)", name, type(error).__name__)
                return False

            for candidate in page.candidates:
                if self._stop.is_set():
                    return success
                if not process(candidate):
                    success = False

            # A page can be empty while later Tickets are still eligible.
            if page.next_after_ticket_id is None:
                break
            if cursor is not None and page.next_after_ticket_id <= cursor:
                logger.error("%s discovery cursor did not advance", name)
                return False
            cursor = page.next_after_ticket_id
        return success

    def _discover_recovery(self, *, limit: int, after_ticket_id: UUID | None) -> RecoveryDiscoveryPage:
        with self._recovery() as service:
            return service.discover_candidates(limit=limit, after_ticket_id=after_ticket_id)

    def _recover(self, candidate: RecoveryCandidate) -> bool:
        try:
            with self._recovery() as service:
                outcome = service.recover_candidate(candidate)
        except Exception as error:
            logger.error("Ticket %s recovery failed (%s)", candidate.ticket_id, type(error).__name__)
            return False
        if outcome == "reconcile":
            logger.warning("Ticket %s needs an active reconciliation TicketType", candidate.ticket_id)
            return False
        if outcome == "manual":
            logger.warning("Ticket %s needs %s recovery", candidate.ticket_id, outcome)
            return False
        if outcome == "requested":
            logger.info("Ticket %s reconciliation requested", candidate.ticket_id)
            return True
        if outcome != "no_work":
            logger.info("Ticket %s recovery %s", candidate.ticket_id, outcome)
        return True

    def _run_ticket(self, ticket_id: UUID, *, expected_wait: tuple[StepType, UUID] | None = None) -> bool:
        try:
            result = self._manager.run_ticket(
                ticket_id, should_stop=self._stop.is_set, expected_wait=expected_wait,
            )
        except JobAttemptCommitError as error:
            logger.error("Unconfirmed commit for Ticket %s, JobAttempt %s", ticket_id, error.job_attempt_id)
            return False
        except Exception as error:
            logger.error("Ticket %s execution stopped (%s)", ticket_id, type(error).__name__)
            return False

        if result.disposition not in ("closed", "waiting", "no_work"):
            logger.warning("Ticket %s returned %s", ticket_id, result.disposition)
            return False
        logger.info("Ticket %s returned %s", ticket_id, result.disposition)
        return True
