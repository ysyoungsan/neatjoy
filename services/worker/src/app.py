"""Worker process entry point."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

from .config import WorkerConfig

if TYPE_CHECKING:
    from sqlalchemy import Engine
    from backend_core.schemas.workflow import InputSource
    from executors.step_executor import InputResolver
    from handlers.registry import HandlerRegistry
    from worker import Worker


def build_worker(
    engine: Engine,
    config: WorkerConfig,
    *,
    handlers: HandlerRegistry | None = None,
    input_resolvers: dict[InputSource, InputResolver] | None = None,
) -> Worker:
    """Assemble process-local dependencies after configuration validation."""
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from flows.job_flow import JobFlow
    from handlers.registration import build_handler_registry
    from managers.job_flow_manager import JobFlowManager
    from managers.ticket_flow_manager import TicketFlowManager
    from services.input_registration import build_input_resolvers
    from services.job_recovery import JobRecoveryService
    from worker import Worker

    def session_factory() -> Session:
        return Session(engine)

    if handlers is None:
        handlers = build_handler_registry(session_factory)
    if not handlers:
        logging.warning(
            "No business handlers registered. Tickets can be initialised or closed. Jobs will remain unclaimed."
        )

    jobs = JobFlowManager(
        session_factory, handlers, worker_id=str(uuid4()), config=config,
        input_resolvers=build_input_resolvers(session_factory, input_resolvers),
    )
    route = JobFlow().determine_eligible_step

    @contextmanager
    def recovery():
        # One short transaction per page or candidate. A busy Ticket must
        # not hold up the rest of the polling loop indefinitely.
        with jobs.session_factory() as session, session.begin():
            session.execute(
                text("SELECT set_config('lock_timeout', :timeout, true), "
                     "set_config('statement_timeout', :timeout, true)"),
                {"timeout": f"{config.database_timeout_seconds * 1000}ms"},
            )
            yield JobRecoveryService(
                session, route, supports_retry=handlers.supports_retry,
                automatic_reconciliation=config.recovery_budget.reconciliation_max_attempts > 0,
            )

    return Worker(TicketFlowManager(jobs), config, recovery=recovery)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Poll NeatJoy Tickets")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-config", action="store_true", help="Validate settings and exit")
    mode.add_argument("--once", action="store_true", help="Run one complete discovery sweep and exit")
    args = parser.parse_args(argv)
    try:
        config = WorkerConfig.from_env(require_openai_key=False)
    except ValueError as error:
        print(f"Invalid Worker configuration. {error}", file=sys.stderr)
        return 1

    if args.check_config:
        print("Worker configuration validated.")
        return 0

    from backend_core.database import create_database_engine

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        engine = create_database_engine(os.getenv("DATABASE_URL", ""))
    except Exception:
        logging.error("Set DATABASE_URL to a valid postgresql+psycopg URL")
        return 1

    previous = {}
    try:
        worker = build_worker(engine, config)

        def request_stop(signum, frame):
            worker.stop()

        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.signal(signum, request_stop)
        if args.once:
            return 0 if worker.poll_once() else 1
        logging.info("Worker polling started")
        worker.run()
        return 0
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
