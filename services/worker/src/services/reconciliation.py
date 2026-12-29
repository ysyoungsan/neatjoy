"""Run a read-only investigation and commit both Tickets together."""

import logging
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models import JobOutput
from backend_core.repositories.reconciliation import Investigation, LockedInvestigation, ReconciliationRepository
from backend_core.repositories.step_run import FinalisedStepRun, StepRunRepository
from backend_core.schemas.reconciliation import (
    RECONCILIATION_OUTPUT, InvestigationRecord, ReconciliationResult,
)
from backend_core.schemas.workflow import StepResult, WorkflowDefinition
from config import RecoveryBudgetConfig
from executors.step_executor import StepExecutor
from handlers.registry import HandlerRegistry
from schemas import StepExecutionContext


class ReconciliationService:
    def __init__(
        self, session_factory: Callable[[], Session], handlers: HandlerRegistry,
        executor: StepExecutor, budget: RecoveryBudgetConfig,
    ):
        self._sessions = session_factory
        self._handlers = handlers
        self._executor = executor
        self._budget = budget

    def _investigate(self, investigation: Investigation, ticket_id: UUID) -> InvestigationRecord:
        request = investigation.request
        record = InvestigationRecord(
            request=request, source_version=investigation.source_version, disposition="unverified",
        )
        key = investigation.step.handler
        limit = self._budget.reconciliation_max_attempts
        if request.initiated_by == "owner":
            limit = max(1, limit)
        if investigation.number > limit or not self._handlers.supports_investigation(key):
            return record
        inputs = {
            **request.model_dump(), "operation_key": investigation.operation_key,
            "request_json": investigation.original_request, "reconciliation_ticket_id": ticket_id,
            "reconciliation_step_run_id": investigation.run_id,
        }
        try:
            probe = self._handlers.resolve_reconciliation(key)
            result = probe(deepcopy(inputs))
        except Exception:
            # Never persist provider error bodies or convert a timeout to "no effect".
            record.disposition = "probe_failed"
            return record
        now = self._database_time()
        try:
            if not isinstance(result, ReconciliationResult):
                return record
            finding = ReconciliationResult.model_validate(result)
            if not investigation.matches(finding, now):
                return record
            if finding.step_result is not None:
                self._executor.validate_result(investigation.step, finding.step_result)
            if finding.outcome == "unresolved":
                record.disposition = "unresolved"
            elif self._handlers.verify_evidence(key, deepcopy(inputs), finding.model_copy(deep=True)):
                record.disposition = "applied"
            else:
                return record
            record.finding = finding
        except Exception:
            # An invalid finding or unavailable independent verifier cannot grant recovery.
            return record
        return record

    def _database_time(self) -> datetime:
        with self._sessions() as session:
            return session.scalar(select(func.clock_timestamp()))

    def _schedule(
        self, current: LockedInvestigation, record: InvestigationRecord, now: datetime,
    ) -> None:
        """Only schedule another read-only probe. A fresh finding is required after a delay."""
        observation = current.investigation
        retry_due = now
        try:
            if record.disposition == "applied" and record.finding.outcome == "confirmed_no_effect":
                if not current.retry_permitted(self._handlers.supports_retry):
                    record.disposition = "retry_blocked"
                    return
                delay = observation.step.get_recovery_config().retry_delay_seconds
                retry_due = observation.block.created_at + timedelta(seconds=delay)
                if retry_due > now:
                    record.disposition = "unresolved"
            if (record.disposition in ("probe_failed", "unresolved")
                    and observation.number < self._budget.reconciliation_max_attempts):
                next_probe = now + timedelta(seconds=self._budget.reconciliation_delay_seconds)
                record.not_before = max(retry_due, next_probe)
        except OverflowError:
            record.disposition = "retry_blocked"

    def execute(
        self, context: StepExecutionContext, run_id: UUID, assert_healthy: Callable[[], None],
    ) -> FinalisedStepRun:
        ticket_id = context.state_data.ticket.id
        identity = dict(
            ticket_id=ticket_id, job_id=context.job_id, job_attempt_id=context.job_attempt_id,
            lease_token=context.lease_token, step_run_id=run_id, expected_state_version=context.state_version,
        )
        with self._sessions() as session, session.begin():
            before = ReconciliationRepository(session).lock(**identity)
        # Both the probe and the independent verifier run with no open transaction.
        record = self._investigate(before.investigation, ticket_id) if before else None
        assert_healthy()
        with self._sessions() as session, session.begin():
            repository = ReconciliationRepository(session)
            current = repository.lock(**identity)
            if current is None or before is None:
                # The original block has been superseded. Retire only this investigation.
                return StepRunRepository(session).finalise_step_run(
                    **identity, result=StepResult(status="completed"),
                    resolve_transition=WorkflowDefinition.resolve_transition,
                )
            if current.investigation != before.investigation:
                raise ValueError("Investigation source changed during verification")
            self._schedule(current, record, session.scalar(select(func.clock_timestamp())))
            applied = record.disposition == "applied"
            finalised = StepRunRepository(session).finalise_step_run(
                **identity, result=StepResult(status="completed" if applied else "waiting"),
                resolve_transition=WorkflowDefinition.resolve_transition,
            )
            # Audit evidence belongs to this run. Keep it outside business output selections.
            session.add(JobOutput(
                job_id=context.job_id, produced_by_step_run_id=run_id, key=RECONCILIATION_OUTPUT,
                type="value", value_json=record.model_dump(mode="json"),
            ))
            if applied:
                repository.apply(current, ticket_id, record.finding, self._handlers.supports_retry)
            elif record.not_before is None:
                logging.warning("Investigation %s needs owner review (%s)", ticket_id, record.disposition)
            return finalised
