"""Sequential polling of durable Jobs. JobFlowManager owns every claim and lease."""

import logging
from threading import Event

from backend_core.repositories.job_discovery import JobCandidate
from config import WorkerConfig
from managers.job_flow_manager import JobAttemptCommitError, JobClaimRejected, JobFlowManager


logger = logging.getLogger(__name__)


class Worker:
    def __init__(self, manager: JobFlowManager, config: WorkerConfig):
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
                page = self._manager.discover_jobs(
                    limit=self._config.poll_batch_size, after_ticket_id=cursor,
                )
            except Exception as error:
                # Driver errors can include credentials and SQL parameters.
                logger.error("Job discovery failed (%s)", type(error).__name__)
                return False

            for candidate in page.candidates:
                if self._stop.is_set():
                    return success
                if not self._run_candidate(candidate):
                    success = False

            # A page can be empty while later Tickets are still eligible.
            if page.next_after_ticket_id is None:
                break
            if cursor is not None and page.next_after_ticket_id <= cursor:
                logger.error("Job discovery cursor did not advance")
                return False
            cursor = page.next_after_ticket_id
        return success

    def _run_candidate(self, candidate: JobCandidate) -> bool:
        job_id = candidate["job_id"]
        try:
            result = self._manager.run_job(**candidate)
        except JobClaimRejected:
            # Another Worker or a new business event may have changed eligibility.
            logger.info("Job %s was no longer eligible at claim time", job_id)
            return True
        except JobAttemptCommitError as error:
            logger.error("Unconfirmed commit for Job %s, Attempt %s", job_id, error.job_attempt_id)
            return False
        except Exception as error:
            # Never retry the candidate or finalise its Attempt here.
            logger.error("Job %s execution stopped (%s)", job_id, type(error).__name__)
            return False

        if result.status in ("failed", "recovery_required"):
            logger.warning("Job %s returned %s", job_id, result.status)
            return False
        logger.info("Job %s returned %s", job_id, result.status)
        return True
