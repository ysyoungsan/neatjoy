"""Shared eligibility rules. Claims repeat discovery checks under the Ticket lock."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased

from backend_core.db.models.appointment import Appointment
from backend_core.db.models.approval import Approval
from backend_core.db.models.input_request import InputRequest
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.job_output import JobOutput
from backend_core.db.models.payment import Payment
from backend_core.db.models.quote import Quote
from backend_core.db.models.step_run import StepRun
from backend_core.db.models.ticket import Ticket
from backend_core.db.models.workflow import Workflow
from backend_core.schemas.booking import OWNER_APPROVAL_HANDLER, OWNER_APPROVAL_OUTPUT, QUOTE_APPROVAL_HANDLER
from backend_core.schemas.reconciliation import RECONCILIATION_OUTPUT, RECONCILIATION_STEP, InvestigationRecord
from backend_core.schemas.recovery_resolution import RecoveryResolution
from backend_core.schemas.state import JobProgress, StateData
from backend_core.schemas.workflow import StepDefinition, WorkflowDefinition

from .approval import ApprovalRepository
from .job_output import JobOutputRepository


# A reconciliation Ticket's evidence is domain-specific. Only a trusted backend
# operation may verify it, using the same transaction and no external calls.
VerifyReconciliation = Callable[[Session, UUID, JobAttempt, StepRun, RecoveryResolution], bool]


@dataclass(frozen=True)
class PendingWait:
    """One selected wait per Ticket, including a reservation interrupted before Step start."""

    step: StepDefinition
    run_id: UUID
    outputs: list[JobOutput]

    def reference(self, key: str, entity: str) -> UUID | None:
        # check_history validated the selected output's producer and reference shape.
        for row in self.outputs:
            if row.key == key and row.type == "reference" and row.value_json["entity"] == entity:
                record_id = UUID(row.value_json["id"])
                return record_id if row.value_json["id"] == str(record_id) else None
        return None

    def matches_approval(self, approval: Approval, requester: StepRun, job_id: UUID) -> bool:
        """A retry may have published a request committed by its interrupted predecessor."""
        if self.step.handler == QUOTE_APPROVAL_HANDLER and approval.decision_maker != "customer":
            return False
        for output in self.outputs:
            if (output.job_id == job_id and output.produced_by_step_run_id == self.run_id
                    and any(d.key == output.key and d.entity == "Approval" for d in self.step.outputs)
                    and self.reference(output.key, "Approval") == approval.id):
                return requester.id == self.run_id or (
                    self.step.handler in (OWNER_APPROVAL_HANDLER, QUOTE_APPROVAL_HANDLER) and requester.status == "failed"
                    and requester.step_key == self.step.key
                    and requester.operation_key == f"{job_id}:{self.step.key}"
                )
        return False


class ClaimRules:
    """Evaluate Job order, eligibility and recorded recovery decisions without database access."""

    @staticmethod
    def check_job_order(progress: StateData, index: int, version: int) -> None:
        if progress.ticket.status == "open":
            if version != 1 or index != 0:
                raise ValueError("Only the first Job may start an open Ticket at version 1")
            progress.require_initial()
        elif progress.ticket.status != "in_progress":
            raise ValueError("Ticket is not in_progress")
        job = progress.jobs[index]
        if any(item.status != "completed" for item in progress.jobs[:index]):
            raise ValueError("Previous Jobs are not completed")
        if any(item.outcome == "declined" for item in progress.jobs[:index]):
            raise ValueError("Previous Job has declined outcome")
        if job.status == "idle" and any(step.status != "idle" for step in job.steps):
            raise ValueError("First claim requires all Job Steps to be idle")
        if any(step.status in ("running", "waiting", "failed")
               for item in progress.jobs[:index] for step in item.steps):
            raise ValueError("Previous Job has unresolved Step progress")
        future_jobs = progress.jobs[index + 1:]
        if any(item.status != "idle" or any(step.status != "idle" for step in item.steps)
               for item in future_jobs):
            raise ValueError("Later Jobs are not untouched and idle")

    @staticmethod
    def check_attempts(
        progress: StateData, job: JobProgress | None, attempts: list[JobAttempt],
    ) -> JobAttempt | None:
        if any(a.status == "running" or a.ended_at is None for a in attempts):
            raise ValueError("Ticket has an unfinished JobAttempt; recovery required")
        history = defaultdict(list)
        for attempt in attempts:
            history[attempt.job_id].append(attempt)
        for item in progress.jobs:
            prior = history[item.id]
            if item.status == "idle" and prior:
                raise ValueError("Idle Job has existing attempt history; recovery required")
            if item.status != "idle" and not prior:
                raise ValueError("Missing JobAttempt history")
            prior.sort(key=lambda a: a.attempt_no)
            if any(a.attempt_no != number for number, a in enumerate(prior, 1)):
                raise ValueError("Inconsistent JobAttempt numbering")
            if any(a.status == "completed" or a.ended_at > b.started_at for a, b in zip(prior, prior[1:])):
                raise ValueError("Inconsistent JobAttempt history")
            if item.status == "completed" and prior[-1].status not in ("completed", "failed"):
                raise ValueError("Previous Job has no completed result")

        if job is None:
            return None
        previous = history[job.id][-1] if history[job.id] else None
        if job.status == "running" and (
            previous is None or previous.status != "failed" or previous.recovery_json is None
        ):
            raise ValueError("Missing recovery resolution")
        return previous

    @staticmethod
    def activate_job(progress: StateData, index: int, wait_id: UUID | None) -> StateData:
        data = progress.model_dump(mode="json")
        if progress.ticket.status == "open":
            data["ticket"]["status"] = "in_progress"
        if index >= len(progress.jobs):
            raise ValueError("Missing prior wait reservation")
        job = data["jobs"][index]
        if wait_id is not None:
            selected = next((s for s in job["steps"] if s["step_run_id"] == str(wait_id)), None)
            if job["status"] != "waiting" or not selected or selected["status"] != "waiting":
                raise ValueError("Missing prior wait reservation")
            selected.update(status="idle", step_run_id=None, outcome=None)
        job["status"] = "running"
        return StateData.model_validate(data)

    @staticmethod
    def selected_wait(
        progress: StateData, index: int, step: StepDefinition, previous: JobAttempt | None,
        runs: list[StepRun], reserved_run_id: UUID | None, before_data: dict | None,
    ) -> UUID | None:
        job = progress.jobs[index]
        wait_id = None
        if job.status == "waiting":
            wait_id = next(s.step_run_id for s in job.steps if s.key == step.key)
            # check_history already verified any ownership release after a saved wait.
            if (previous is None or previous.status not in ("yielded", "failed")
                    or not any(r.id == wait_id and r.job_attempt_id == previous.id and r.status == "yielded"
                               for r in runs)):
                raise ValueError("Wait does not belong to the previous JobAttempt")
        elif reserved_run_id is not None:
            # Verify the snapshot immediately before reservation or repair. Both
            # paths must recheck the response belonging to the original yield.
            prior = StateData.model_validate(before_data) if before_data is not None else None
            if prior is None or index >= len(prior.jobs):
                raise ValueError("Missing prior wait reservation")
            if prior.jobs[index].status == "waiting":
                prior = ClaimRules.activate_job(prior, index, reserved_run_id)
            else:
                interrupted = next((s for s in prior.jobs[index].steps if s.key == step.key), None)
                if (interrupted is None or interrupted.status != "running"
                        or not any(r.id == interrupted.step_run_id and r.status == "failed"
                                   and r.operation_key == f"{job.id}:{step.key}" for r in runs)):
                    raise ValueError("Missing interrupted wait execution")
                interrupted.status, interrupted.step_run_id = "idle", None
            if prior != progress:
                raise ValueError("Missing prior wait reservation")
            wait_id = reserved_run_id
        return wait_id

    @staticmethod
    def entry_step(
        workflow: WorkflowDefinition, job: JobProgress, *, closing: bool = False,
    ) -> StepDefinition | None:
        """Replay the pinned route, including skips, instead of trusting the Job summary."""
        if [s.key for s in workflow.steps] != [s.key for s in job.steps]:
            raise ValueError("Workflow and State steps do not match")

        target = workflow.steps[0].key
        for index, (definition, saved) in enumerate(zip(workflow.steps, job.steps)):
            if closing and target == "$declined" and saved.status in ("idle", "skipped"):
                continue
            if saved.key != target:
                if saved.status != "skipped":
                    raise ValueError("Saved Step does not match pinned route")
                continue
            if saved.status == "completed":
                target = workflow.resolve_transition(saved.key, saved.outcome)
                continue
            expected = "waiting" if job.status == "waiting" else "idle"
            if closing and job.status == "failed":
                expected = "failed"
            if (job.status == "completed" or saved.status != expected
                    or any(s.status != "idle" for s in job.steps[index + 1:])):
                raise ValueError("Job has no eligible Step on the pinned route")
            return definition

        if closing and target == "$declined" and job.status == "completed" and job.outcome == "declined":
            return None
        if job.status != "completed" or target != "$completed" or job.outcome is not None:
            raise ValueError("Job completion does not match pinned route")
        return None

    @staticmethod
    def read_recovery_resolution(attempt: JobAttempt, now: datetime) -> RecoveryResolution | None:
        """Validate the failed owner's lease and the timing of its recorded decision."""
        if (attempt.status != "failed" or attempt.ended_at is None
                or attempt.lease_expires_at > attempt.ended_at
                or (attempt.error_json or {}).get("code") != "lease_expired"):
            raise ValueError("Failed JobAttempt requires investigation")
        if attempt.recovery_json is None:
            return None
        decision = RecoveryResolution.model_validate(attempt.recovery_json)
        if not attempt.ended_at <= decision.resolved_at <= now:
            raise ValueError("Invalid recovery resolution time")
        return decision

    @staticmethod
    def can_retry_step(
        step: StepDefinition, retries_used: int, supports_retry: Callable[[str], bool] | None,
        *, reconciled: bool = False,
    ) -> bool:
        """Check the pinned limit and capability before authorising another execution."""
        policy = step.get_recovery_config()
        if retries_used >= policy.max_retries:
            return False
        permitted = policy.policy == "retry" or (policy.policy == "reconcile" and reconciled)
        return permitted and supports_retry is not None and supports_retry(step.handler) is True


class ClaimRepository:
    """Load and validate claim evidence with the current transaction's locks."""

    def __init__(self, session: Session):
        self._session = session

    def load_workflows(self, workflow_ids: set[UUID]) -> dict[UUID, WorkflowDefinition]:
        workflows = {
            row.id: WorkflowDefinition.model_validate(row.definition)
            for row in self._session.execute(
                select(Workflow.id, Workflow.definition).where(Workflow.id.in_(workflow_ids))
            ).all()
        }
        if workflows.keys() != workflow_ids:
            raise LookupError("Workflow not found")
        return workflows

    def lock_attempts(self, progress: StateData) -> list[JobAttempt]:
        """Call only after locking the Ticket and verifying its Job IDs."""
        job_ids = [item.id for item in progress.jobs]
        return list(self._session.scalars(
            select(JobAttempt).where(JobAttempt.job_id.in_(job_ids))
            .order_by(JobAttempt.id).with_for_update(of=JobAttempt)
            .execution_options(populate_existing=True)
        ).all())

    def lock_runs_and_outputs(self, progress: StateData) -> tuple[list[StepRun], list[JobOutput]]:
        job_ids = [item.id for item in progress.jobs]
        runs = self._session.scalars(
            select(StepRun).join(JobAttempt, StepRun.job_attempt_id == JobAttempt.id)
            .where(JobAttempt.job_id.in_(job_ids))
            .order_by(StepRun.id).with_for_update(of=StepRun)
            .execution_options(populate_existing=True)
        ).all()
        if any(run.status == "running" or run.ended_at is None for run in runs):
            raise ValueError("Ticket has an unfinished StepRun; recovery required")
        outputs = self._session.scalars(
            select(JobOutput).where(JobOutput.job_id.in_(job_ids), JobOutput.id.in_(progress.outputs.values()))
            .execution_options(populate_existing=True)
        ).all() if progress.outputs else []
        return list(runs), list(outputs)

    def check_history(
        self, progress: StateData, workflows: dict[UUID, WorkflowDefinition],
        attempts: list[JobAttempt], runs: list[StepRun], outputs: list[JobOutput],
        entries: dict[UUID, StepDefinition | None], now: datetime,
        supports_retry: Callable[[str], bool] | None,
        verify_reconciliation: VerifyReconciliation | None,
        *, proposed_retry: RecoveryResolution | None = None,
    ) -> UUID | None:
        """Validate normal execution evidence, including a proposed repair before it is written."""
        owners = {a.id: a for a in attempts}
        by_attempt = defaultdict(list)
        by_step = defaultdict(list)
        by_id = {run.id: run for run in runs}
        jobs = {job.id: job for job in progress.jobs}
        keys = {job.id: {step.key for step in job.steps} for job in progress.jobs}
        for run in runs:
            owner = owners[run.job_attempt_id]
            if (run.operation_key != f"{owner.job_id}:{run.step_key}"
                    or run.step_key not in keys[owner.job_id]
                    or not owner.started_at <= run.started_at <= run.ended_at <= owner.ended_at):
                raise ValueError("Invalid StepRun history")
            by_attempt[owner.id].append(run)
            by_step[owner.job_id, run.step_key].append(run)

        confirmed = set()
        retries = {}
        reserved_wait = None
        for attempt in attempts:
            own = by_attempt[attempt.id]
            if attempt.ended_at > now:
                raise ValueError("JobAttempt ends in the future")
            if attempt.status == "completed":
                if jobs[attempt.job_id].status != "completed" or not own or any(r.status != "completed" for r in own):
                    raise ValueError("Invalid completed JobAttempt")
                continue
            stops = [run for run in own if run.status != "completed"]
            stop = stops[0] if len(stops) == 1 else None
            saved_wait = stop is not None and stop.status == "yielded"
            if attempt.status == "yielded":
                if not saved_wait:
                    raise ValueError("Invalid yielded JobAttempt")
                continue
            # Only an explicit closure decision can reach this case. A definitive
            # failure is never an entry point for another normal claim.
            job = jobs[attempt.job_id]
            saved_failure = (
                job.status == "failed" and stop is not None and stop.status == "failed"
                and (stop.error_json or {}).get("code") != "lease_expired"
                and any(s.status == "failed" and s.step_run_id == stop.id for s in job.steps)
            )
            if saved_failure and attempt.recovery_json is None:
                continue
            decision = ClaimRules.read_recovery_resolution(attempt, now)
            if (decision is None and proposed_retry is not None and stop is not None
                    and proposed_retry.resolution == "step_retry_allowed" and proposed_retry.source_step_run_id == stop.id):
                decision = proposed_retry
            if decision is None:
                # Older releases after a saved result have no recovery_json.
                if saved_wait or (job.status == "completed" and own and not stops):
                    continue
                raise ValueError("Missing recovery resolution")
            if decision.resolution == "expired_ownership_released":
                if stops and not (saved_wait or saved_failure):
                    raise ValueError("Ownership release cannot resolve an interrupted Step")
                continue

            source = by_id.get(decision.source_step_run_id)
            if (source is None or source.job_attempt_id != attempt.id or source.status != "failed"
                    or (source.error_json or {}).get("code") != "lease_expired"
                    or any(r.id != source.id and (r.status != "completed" or r.ended_at > source.started_at)
                           for r in own)):
                raise ValueError("Recovery resolution does not match the interrupted StepRun")
            if decision.reconciliation_ticket_id is not None:
                if (decision.reconciliation_ticket_id == progress.ticket.id
                        or verify_reconciliation is None
                        or verify_reconciliation(self._session, progress.ticket.id, attempt, source, decision) is not True):
                    raise ValueError("Missing verified reconciliation evidence")
            if decision.resolution == "confirmed_completed":
                confirmed.add(source.id)
            else:
                retries[source.id] = decision

        for job in progress.jobs:
            workflow = workflows[job.workflow_id]
            for step, saved in zip(workflow.steps, job.steps):
                history = by_step[job.id, step.key]
                if not history:
                    if saved.step_run_id is not None:
                        raise ValueError("Selected StepRun not found")
                    continue

                history.sort(key=lambda r: owners[r.job_attempt_id].attempt_no)
                if len({r.job_attempt_id for r in history}) != len(history):
                    raise ValueError("Repeated StepRun within one JobAttempt")
                if any(r.status != "yielded" and r.id not in retries for r in history[:-1]):
                    raise ValueError("Invalid repeated Step execution")
                last = history[-1]
                if (step.type == "event" and step.handler == "await_payment"
                        and saved.status == "waiting" and any(r.status == "yielded" for r in history[:-1])):
                    raise ValueError("Payment response already reserved for this Step")
                if saved.status == "idle":
                    if entries[job.id] != step:
                        raise ValueError("History exists beyond the eligible Step")
                    if last.status == "yielded":
                        reserved_wait = last.id
                        continue
                    if last.id not in retries:
                        raise ValueError("Idle Step has no verified retry decision")
                    # Each earlier approved failure has a subsequent execution.
                    # The latest decision is still pending its first retry run.
                    used = sum(r.id in retries for r in history[:-1])
                    reconciled = retries[last.id].reconciliation_ticket_id is not None
                    if ((now - last.ended_at).total_seconds() < step.get_recovery_config().retry_delay_seconds
                            or not ClaimRules.can_retry_step(step, used, supports_retry, reconciled=reconciled)):
                        raise ValueError("Step retry is not permitted")
                    reserved_wait = next((r.id for r in reversed(history) if r.status == "yielded"), None)
                    continue

                status = "completed" if last.id in confirmed else last.status
                expected_status = {"waiting": "yielded", "completed": "completed", "failed": "failed"}
                if (last.id != saved.step_run_id or status != expected_status.get(saved.status)
                        or (last.id not in confirmed and last.outcome != saved.outcome)):
                    raise ValueError("Selected StepRun does not match State")

        self._check_outputs(progress, workflows, owners, by_id, confirmed, outputs)
        return reserved_wait

    @staticmethod
    def _check_outputs(
        progress: StateData, workflows: dict[UUID, WorkflowDefinition],
        owners: dict[UUID, JobAttempt], runs: dict[UUID, StepRun],
        confirmed: set[UUID], outputs: list[JobOutput],
    ) -> None:
        if {row.key: row.id for row in outputs} != progress.outputs:
            raise ValueError("Selected JobOutput does not match State")

        # A later Step may replace an earlier selection. An old value cannot
        # stand in for a missing required output from a later completed Step.
        declarations = {}
        required = {}
        positions = {}
        for job in progress.jobs:
            for step, saved in zip(workflows[job.workflow_id].steps, job.steps):
                position = len(positions)
                positions[job.id, step.key] = position
                for output in step.outputs:
                    declarations[job.id, step.key, output.key] = output
                    if saved.status == "completed" and output.required:
                        required[output.key] = position
        if required.keys() - progress.outputs.keys():
            raise ValueError("Required JobOutput is missing")
        for output in outputs:
            producer = runs.get(output.produced_by_step_run_id)
            if (producer is None or owners[producer.job_attempt_id].job_id != output.job_id
                    or (producer.status not in ("completed", "yielded") and producer.id not in confirmed)):
                raise ValueError("Invalid JobOutput producer")
            declaration = declarations.get((output.job_id, producer.step_key, output.key))
            if (declaration is None or output.type != declaration.type
                    or positions[output.job_id, producer.step_key] < required.get(output.key, 0)):
                raise ValueError("JobOutput does not match pinned Workflow")
            JobOutputRepository.validate_reference_shape(declaration, output.value_json)

    def _read_response(self, statement, lock_response_id: UUID | None):
        if lock_response_id is not None:
            statement = statement.with_for_update()
        return self._session.execute(statement.execution_options(populate_existing=True))

    @staticmethod
    def _approval_query(target, lock_response_id: UUID | None):
        statement = (
            select(Approval, StepRun, JobAttempt.job_id, target)
            .join_from(Approval, StepRun).join_from(StepRun, JobAttempt)
        )
        if lock_response_id is not None:
            statement = statement.where(Approval.id == lock_response_id)
        return statement

    def wait_responses(
        self, waits: dict[UUID, PendingWait], *, lock_response_id: UUID | None = None,
    ) -> dict[UUID, UUID]:
        """Resolve a discovery batch, or lock the exact response for a single claim."""
        if lock_response_id is not None and len(waits) != 1:
            raise ValueError("Only one Ticket can reserve a response")

        responses = {}
        investigations = {w.run_id: ticket for ticket, w in waits.items() if w.step.handler == RECONCILIATION_STEP}
        if investigations:
            query = select(JobOutput).where(
                JobOutput.produced_by_step_run_id.in_(investigations), JobOutput.key == RECONCILIATION_OUTPUT,
            )
            now = self._session.scalar(select(func.clock_timestamp()))
            for output in self._read_response(query, lock_response_id).scalars():
                ticket_id = investigations[output.produced_by_step_run_id]
                try:
                    record = InvestigationRecord.model_validate(output.value_json)
                except ValueError:
                    continue
                if (record.disposition in ("unresolved", "probe_failed") and output.type == "value"
                        and (record.finding is None or record.finding.reconciliation_step_run_id == output.produced_by_step_run_id)
                        and record.not_before is not None and record.not_before <= now):
                    responses[ticket_id] = output.id

        inputs = {w.run_id: ticket for ticket, w in waits.items() if w.step.type == "input_request"}
        if inputs:
            query = select(InputRequest).where(InputRequest.step_run_id.in_(inputs)).order_by(InputRequest.id)
            requests = defaultdict(list)
            for request in self._read_response(query.limit(2) if lock_response_id else query, lock_response_id).scalars():
                requests[request.step_run_id].append(request)
            now = self._session.scalar(select(func.clock_timestamp()))
            for run_id, rows in requests.items():
                ticket = inputs[run_id]
                request = rows[0]
                if (len(rows) == 1 and request.status == "responded" and isinstance(request.response_json, dict)
                        and request.responded_at is not None and request.responded_at <= now
                        and all(waits[ticket].reference(d.key, "InputRequest") == request.id
                                for d in waits[ticket].step.outputs if d.entity == "InputRequest")):
                    responses[ticket] = request.id

        approvals = {ticket: w for ticket, w in waits.items() if w.step.type == "approval"}
        owners = {ticket for ticket, w in approvals.items() if w.step.handler == OWNER_APPROVAL_HANDLER}
        quote_tickets = approvals.keys() - owners

        if owners:
            query = self._approval_query(Ticket, lock_response_id).join_from(Approval, Ticket).where(
                Approval.ticket_id.in_(owners), Approval.decision_maker == "owner",
                Approval.target_type == "Ticket", Approval.target_id == Ticket.id,
            )
            rows = self._read_response(query, lock_response_id).all()
            now = self._session.scalar(select(func.clock_timestamp()))
            for row in rows:
                approval = row.Approval
                wait = approvals[approval.ticket_id]
                if (wait.matches_approval(approval, row.StepRun, row.job_id)
                        and approval.id == wait.reference(OWNER_APPROVAL_OUTPUT, "Approval")
                        and approval.id == ApprovalRepository.owner_approval_id(row.Ticket, row.StepRun.operation_key)
                        and ApprovalRepository.timely_decision(approval, now)):
                    responses[approval.ticket_id] = approval.id

        if quote_tickets:
            latest = aliased(Quote)
            current_quote = (
                select(latest.id).where(latest.ticket_id == Approval.ticket_id)
                .order_by(latest.revision.desc()).limit(1).correlate(Approval).scalar_subquery()
            )
            query = self._approval_query(Quote, lock_response_id).join_from(Approval, Quote, Quote.id == current_quote).where(
                Approval.ticket_id.in_(quote_tickets), Approval.target_type == "Quote", Approval.target_id == Quote.id,
            )
            rows = self._read_response(query, lock_response_id).all()
            now = self._session.scalar(select(func.clock_timestamp()))
            for row in rows:
                approval = row.Approval
                quote = row.Quote
                wait = approvals[approval.ticket_id]
                if (wait.matches_approval(approval, row.StepRun, row.job_id)
                        and ApprovalRepository.timely_decision(approval, now)
                        and quote.id == wait.reference("quote", "Quote")
                        and quote.status in ("offered", "accepted" if approval.decision == "approved" else "declined")
                        and (quote.expires_at is None or approval.decided_at < quote.expires_at)):
                    responses[approval.ticket_id] = approval.id

        payments = {ticket: w for ticket, w in waits.items()
                    if w.step.type == "event" and w.step.handler == "await_payment"}
        if payments:
            query = select(Payment, Appointment.ticket_id).join(Appointment, Appointment.id == Payment.appointment_id).where(
                Appointment.ticket_id.in_(payments),
                Payment.id.in_([w.reference("payment", "Payment") for w in payments.values()]),
            )
            if lock_response_id is not None:
                query = query.where(Payment.id == lock_response_id)
            rows = self._read_response(query, lock_response_id).all()
            now = self._session.scalar(select(func.clock_timestamp()))
            for row in rows:
                payment = row.Payment
                wait = payments[row.ticket_id]
                if (wait.reference("payment", "Payment") == payment.id
                        and wait.reference("appointment", "Appointment") == payment.appointment_id
                        and payment.status == "succeeded" and payment.purpose == "charge"
                        and payment.provider_reference and payment.paid_at is not None and payment.paid_at <= now):
                    responses[row.ticket_id] = payment.id
        return responses
