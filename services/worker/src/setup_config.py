"""One-off configuration publication. Never run by the polling loop."""

import argparse
import json
import os
import sys
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from backend_core.config import BookingConfig
from backend_core.database import Database
from backend_core.repositories.configuration import ConfigurationRepository
from backend_core.schemas.booking import (
    GENERATE_QUOTE_HANDLER, OWNER_APPROVAL_HANDLER, QUOTE_APPROVAL_HANDLER, VALIDATE_REQUEST_HANDLER,
)
from backend_core.schemas.booking_rules import BOOKING_RULE_KEYS, BookingRules
from backend_core.schemas.setup import TicketTypeConfig, WorkflowConfig
from backend_core.schemas.workflow import StepDefinition, WorkflowDefinition
from executors.step_executor import StepExecutor
from handlers.registration import HandlerRegistryFactory
from services.input_registration import InputResolverFactory


class ConfigSetup:
    DEFAULT_DIRECTORY = Path(__file__).resolve().parents[3] / "infra/local"

    def __init__(self, database: Database):
        self._database = database
        self._handlers = HandlerRegistryFactory(database.session).build()
        self._executor = StepExecutor(self._handlers, InputResolverFactory(database.session).build())

    @staticmethod
    def _read_files(directory: Path, schema):
        records = {}
        for path in sorted(directory.glob("*.json")):
            try:
                record = schema.model_validate_json(path.read_bytes())
            except ValidationError as error:
                details = error.errors(include_input=False, include_url=False, include_context=False)
                raise ValueError(f"{path.name} {details}") from None
            if record.key in records:
                raise ValueError(f"Duplicate key {record.key} in {directory.name}/{path.name}")
            records[record.key] = record
        if not records:
            raise ValueError(f"No JSON files in {directory}")
        return records

    @staticmethod
    def _validate_plans(
        workflows: dict[str, WorkflowConfig], ticket_types: dict[str, TicketTypeConfig],
    ) -> None:
        for ticket in ticket_types.values():
            for job in ticket.job_plan.jobs:
                if job.workflow_key not in workflows:
                    raise ValueError(f"TicketType {ticket.key} references unknown Workflow {job.workflow_key}")

        booking_key = BookingConfig.ticket_type_key()
        if booking_key not in ticket_types:
            raise ValueError(f"Missing booking TicketType {booking_key}. Check BOOKING_TICKET_TYPE_KEY.")
        # Quote generation checks the validation and owner decision in the same Job.
        required = {VALIDATE_REQUEST_HANDLER, GENERATE_QUOTE_HANDLER, OWNER_APPROVAL_HANDLER, QUOTE_APPROVAL_HANDLER}
        for job in ticket_types[booking_key].job_plan.jobs:
            steps = workflows[job.workflow_key].definition.steps
            if required.issubset(step.handler for step in steps):
                return
        raise ValueError(f"TicketType {booking_key} requires a Workflow with all booking handlers")

    def _validate_workflow(self, workflow: WorkflowDefinition) -> None:
        for step in workflow.steps:
            if not self._executor.supports_step(step):
                raise ValueError(f"Unsupported handler or input for Step {step.key}")
            policy = step.get_recovery_config().policy
            if policy == "retry" and not self._handlers.supports_retry(step.handler):
                raise ValueError(f"Step {step.key} does not support safe retries")
            if policy == "reconcile" and not self._handlers.supports_investigation(step.handler):
                raise ValueError(f"Step {step.key} has no reconciliation handler")
            self._validate_inputs(step)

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

    def publish(self, directory: Path) -> dict[str, dict[str, int]]:
        rules = BookingRules.model_validate({
            path.stem: json.loads(path.read_bytes())
            for path in sorted((directory / "booking-rules").glob("*.json"))
        })
        workflows = self._read_files(directory / "workflows", WorkflowConfig)
        ticket_types = self._read_files(directory / "ticket-types", TicketTypeConfig)
        for workflow in workflows.values():
            self._validate_workflow(workflow.definition)
        self._validate_plans(workflows, ticket_types)

        with self._database.session() as session, session.begin():
            return ConfigurationRepository(session).publish(
                rules=rules, workflows=workflows, ticket_types=ticket_types,
            )

    @classmethod
    def main(cls, argv: list[str] | None = None) -> int:
        parser = argparse.ArgumentParser(description="Publish booking rules, Workflows and TicketTypes together.")
        parser.add_argument("--directory", type=Path, default=cls.DEFAULT_DIRECTORY,
                            help="Directory containing booking-rules/, workflows/ and ticket-types/")
        options = parser.parse_args(argv)
        try:
            engine = Database.create_engine(os.getenv("DATABASE_URL", ""))
            try:
                published = cls(Database(engine)).publish(options.directory)
            finally:
                engine.dispose()
        except ValidationError as error:
            print(error.errors(include_input=False, include_url=False, include_context=False), file=sys.stderr)
            return 1
        except (OSError, ValueError, LookupError) as error:
            print(f"Invalid configuration: {error}", file=sys.stderr)
            return 1
        except SQLAlchemyError:
            print("Configuration setup failed. Check DATABASE_URL, database access and migrations.", file=sys.stderr)
            return 1
        print(json.dumps(published, sort_keys=True))
        return 0


if __name__ == "__main__":
    raise SystemExit(ConfigSetup.main())
