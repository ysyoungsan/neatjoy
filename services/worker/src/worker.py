"""Poll Tickets sequentially and let TicketFlowManager handle their lifecycle."""

import logging
from threading import Event
from uuid import UUID

from config import WorkerConfig
from managers.job_flow_manager import JobAttemptCommitError
from managers.ticket_flow_manager import TicketFlowManager


logger = logging.getLogger(__name__)


class Worker:
    def __init__(self, manager: TicketFlowManager, config: WorkerConfig):
        self._manager = manager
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
        """Walk all discovery pages once. Return False if any work needs attention."""
        cursor = None
        success = True
        while not self._stop.is_set():
            try:
                page = self._manager.discover_tickets(
                    limit=self._config.poll_batch_size, after_ticket_id=cursor,
                )
            except Exception as error:
                # Driver errors can include credentials and SQL parameters.
                logger.error("Ticket discovery failed (%s)", type(error).__name__)
                return False

            for candidate in page.candidates:
                if self._stop.is_set():
                    return success
                if not self._run_ticket(candidate.ticket_id):
                    success = False

            # A page can be empty while later Tickets are still eligible.
            if page.next_after_ticket_id is None:
                break
            if cursor is not None and page.next_after_ticket_id <= cursor:
                logger.error("Ticket discovery cursor did not advance")
                return False
            cursor = page.next_after_ticket_id
        return success

    def _run_ticket(self, ticket_id: UUID) -> bool:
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
