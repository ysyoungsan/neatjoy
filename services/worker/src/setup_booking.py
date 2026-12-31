"""One-off publication of booking configuration. Never run by the polling loop."""

import argparse
import json
import os
import sys
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from backend_core.config import BookingConfig
from backend_core.database import Database
from backend_core.repositories.booking_setup import BookingSetupRepository
from backend_core.schemas.booking import (
    GENERATE_QUOTE_HANDLER, OWNER_APPROVAL_HANDLER, QUOTE_APPROVAL_HANDLER, VALIDATE_REQUEST_HANDLER,
)
from backend_core.schemas.booking_rules import BOOKING_RULE_KEYS, BookingRules
from backend_core.schemas.workflow import StepDefinition, WorkflowDefinition
from executors.step_executor import StepExecutor
from handlers.registration import HandlerRegistryFactory
from services.input_registration import InputResolverFactory


class BookingSetup:
    DEFAULT_DIRECTORY = Path(__file__).resolve().parents[3] / "infra/local"

    def __init__(self, database: Database):
        self._database = database

    def _validate_workflow(self, workflow: WorkflowDefinition) -> None:
        handlers = HandlerRegistryFactory(self._database.session).build()
        executor = StepExecutor(handlers, InputResolverFactory(self._database.session).build())
        required = {VALIDATE_REQUEST_HANDLER, GENERATE_QUOTE_HANDLER, OWNER_APPROVAL_HANDLER, QUOTE_APPROVAL_HANDLER}
        for step in workflow.steps:
            if not executor.supports_step(step):
                raise ValueError(f"Unsupported handler or input for Step {step.key}")
            policy = step.get_recovery_config().policy
            if policy == "retry" and not handlers.supports_retry(step.handler):
                raise ValueError(f"Step {step.key} does not support safe retries")
            if policy == "reconcile" and not handlers.supports_investigation(step.handler):
                raise ValueError(f"Step {step.key} has no reconciliation handler")
            self._validate_inputs(step)
            required.discard(step.handler)
        if required:
            raise ValueError(f"Missing booking handlers: {', '.join(sorted(required))}")

    @staticmethod
    def _validate_inputs(step: StepDefinition) -> None:
        for item in step.inputs:
            if item.source == "context" and item.key not in BOOKING_RULE_KEYS:
                raise ValueError(f"Unknown booking rule {item.key}")
        required = set()
        if step.handler in (VALIDATE_REQUEST_HANDLER, GENERATE_QUOTE_HANDLER, OWNER_APPROVAL_HANDLER):
            required.add(("ticket", "booking_request"))
        if step.handler in (VALIDATE_REQUEST_HANDLER, GENERATE_QUOTE_HANDLER):
            required.update(("context", key) for key in BOOKING_RULE_KEYS)
        if step.handler == VALIDATE_REQUEST_HANDLER:
            # QuoteRepository reads the validation outcome from this Step key.
            if step.key != VALIDATE_REQUEST_HANDLER:
                raise ValueError(f"Expected Step key {VALIDATE_REQUEST_HANDLER}")
            required.add(("database", "property"))
        if step.handler == QUOTE_APPROVAL_HANDLER:
            required.update({("database", "customer"), ("output", "quote")})
        missing = required - {(item.source, item.key) for item in step.inputs if item.required}
        if missing:
            raise ValueError(f"Step {step.key} is missing required inputs {sorted(missing)}")

    def publish(
        self, directory: Path, *, workflow_key: str, workflow_name: str, ticket_name: str,
    ) -> dict:
        ticket_key = BookingConfig.ticket_type_key()
        BookingConfig.validate_key(workflow_key)
        if any(not name.strip() or len(name) > 150 for name in (workflow_name, ticket_name)):
            raise ValueError("Names must contain 1 to 150 characters")
        rules = BookingRules.model_validate({
            key: json.loads((directory / "booking-rules" / f"{key}.json").read_text(encoding="utf-8"))
            for key in sorted(BOOKING_RULE_KEYS)
        })
        workflow = WorkflowDefinition.model_validate_json((directory / "prepare-quote.json").read_bytes())
        self._validate_workflow(workflow)
        with self._database.session() as session, session.begin():
            return BookingSetupRepository(session).publish(
                rules=rules, definition=workflow, workflow_key=workflow_key, workflow_name=workflow_name,
                ticket_key=ticket_key, ticket_name=ticket_name,
            )

    @classmethod
    def main(cls, argv: list[str] | None = None) -> int:
        parser = argparse.ArgumentParser(description="Publish booking rules, Workflow and TicketType together.")
        parser.add_argument("--directory", type=Path, default=cls.DEFAULT_DIRECTORY,
                            help="Directory containing booking-rules/ and prepare-quote.json")
        parser.add_argument("--workflow-key", default="prepare_quote")
        parser.add_argument("--workflow-name", default="Prepare quote")
        parser.add_argument("--ticket-name", default="Booking")
        options = parser.parse_args(argv)
        try:
            engine = Database.create_engine(os.getenv("DATABASE_URL", ""))
            try:
                published = cls(Database(engine)).publish(**vars(options))
            finally:
                engine.dispose()
        except ValidationError as error:
            print(error.errors(include_input=False, include_url=False, include_context=False), file=sys.stderr)
            return 1
        except (OSError, ValueError, LookupError) as error:
            print(f"Invalid booking setup: {error}", file=sys.stderr)
            return 1
        except SQLAlchemyError:
            print("Booking setup failed. Check DATABASE_URL, database access and migrations.", file=sys.stderr)
            return 1
        print(json.dumps(published, sort_keys=True))
        return 0


if __name__ == "__main__":
    raise SystemExit(BookingSetup.main())
