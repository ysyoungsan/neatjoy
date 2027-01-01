"""Repair interrupted work before normal Ticket polling in each sweep."""

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from threading import Event
from uuid import UUID

from backend_core.repositories.job_discovery import TicketCandidate
from backend_core.repositories.recovery import RecoveryCandidate, RecoveryDiscoveryPage
from config import WorkerConfig
from managers.job_flow_manager import JobAttemptCommitError
from managers.ticket_flow_manager import TicketFlowManager
from services.job_recovery import JobRecoveryService


logger = logging.getLogger(__name__)


class Worker:
    def __init__(
        self, manager: TicketFlowManager, config: WorkerConfig,
        *, recovery: Callable[[], AbstractContextManager[JobRecoveryService]],
    ):
        self._manager = manager
        self._recovery = recovery
        self._config = config
        self._stop = Event()

    def stop(self) -> None:
        """Wake an idle Worker or drain the current Job before taking more work."""
        self._stop.set()

    def run(self) -> None:
        """Start immediately, then wait between sweeps, including after discovery errors."""
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self._config.poll_interval_seconds)

    def poll_once(self) -> bool:
        """Commit repairs first. Normal discovery decides which Tickets can run."""
        recovered = self._poll_pages("Recovery", self._discover_recovery, self._recover)
        executed = self._poll_pages("Ticket", self._manager.discover_tickets, self._run_ticket)
        return recovered and executed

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

    def _run_ticket(self, candidate: TicketCandidate) -> bool:
        ticket_id = candidate.ticket_id
        try:
            result = self._manager.run_ticket(ticket_id, should_stop=self._stop.is_set)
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
