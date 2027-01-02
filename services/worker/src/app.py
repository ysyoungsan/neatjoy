"""Worker process entry point."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

from .config import WorkerConfig

if TYPE_CHECKING:
    from sqlalchemy import Engine
    from backend_core.schemas.workflow import InputSource
    from executors.step_executor import InputResolver
    from handlers.registry import HandlerRegistry
    from services.job_recovery import JobRecoveryService
    from worker import Worker


class WorkerFactory:
    """Assemble process-local dependencies after configuration validation."""

    def __init__(
        self,
        engine: Engine,
        config: WorkerConfig,
        *,
        handlers: HandlerRegistry | None = None,
        input_resolvers: dict[InputSource, InputResolver] | None = None,
    ):
        from backend_core.database import Database
        from flows.job_flow import JobFlow
        from handlers.registration import HandlerRegistryFactory

        self._database = Database(engine)
        self._config = config
        if handlers is None:
            handlers = HandlerRegistryFactory(self._database.session, messaging=config.messaging).build()
        self._handlers = handlers
        self._input_resolvers = input_resolvers
        self._route = JobFlow().determine_eligible_step

    def build(self) -> Worker:
        from managers.job_flow_manager import JobFlowManager
        from managers.ticket_flow_manager import TicketFlowManager
        from services.execution_queue import ExecutionQueue
        from services.input_registration import InputResolverFactory
        from worker import Worker

        if not self._handlers:
            logging.warning(
                "No business handlers registered. Tickets can be initialised or closed. Jobs will remain unclaimed."
            )

        jobs = JobFlowManager(
            self._database.session, self._handlers, worker_id=str(uuid4()), config=self._config,
            input_resolvers=InputResolverFactory(self._database.session).build(self._input_resolvers),
        )
        return Worker(
            TicketFlowManager(jobs), self._config, recovery=self._recovery,
            queue=ExecutionQueue(self._database, self._config),
        )

    @contextmanager
    def _recovery(self) -> Iterator[JobRecoveryService]:
        from services.job_recovery import JobRecoveryService

        # A busy Ticket must not hold up the rest of the sweep.
        with self._database.session() as session, session.begin():
            self._database.set_transaction_timeout(session, self._config.database_timeout_seconds)
            yield JobRecoveryService(
                session, self._route, supports_retry=self._handlers.supports_retry,
                automatic_reconciliation=self._config.recovery_budget.reconciliation_max_attempts > 0,
                messaging=self._config.messaging,
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Process NeatJoy Tickets")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-config", action="store_true", help="Validate settings and exit")
    mode.add_argument("--once", action="store_true", help="Check the queue and run one discovery sweep")
    args = parser.parse_args(argv)
    try:
        config = WorkerConfig.from_env(require_openai_key=False)
    except ValueError as error:
        print(f"Invalid Worker configuration. {error}", file=sys.stderr)
        return 1

    if args.check_config:
        print("Worker configuration validated.")
        return 0

    from backend_core.database import Database

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        engine = Database.create_engine(os.getenv("DATABASE_URL", ""))
    except Exception:
        logging.error("Set DATABASE_URL to a valid postgresql+psycopg URL")
        return 1

    previous = {}
    try:
        worker = WorkerFactory(engine, config).build()

        def request_stop(signum, frame):
            worker.stop()

        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.signal(signum, request_stop)
        if args.once:
            return 0 if worker.poll_once() else 1
        logging.info("Worker listening for Ticket execution and checking periodically")
        worker.run()
        return 0
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
