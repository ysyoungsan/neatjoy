"""Evidence checked under the Ticket lock before a normal Job claim."""

from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend_core.db.models.appointment import Appointment
from backend_core.db.models.approval import Approval
from backend_core.db.models.input_request import InputRequest
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.job_output import JobOutput
from backend_core.db.models.payment import Payment
from backend_core.db.models.quote import Quote
from backend_core.db.models.step_run import StepRun
from backend_core.schemas.recovery_resolution import RecoveryResolution
from backend_core.schemas.state import JobProgress, StateData
from backend_core.schemas.workflow import StepDefinition, WorkflowDefinition

from .job_output import JobOutputRepository


# A reconciliation Ticket's evidence is domain-specific. Only a trusted backend
# operation may verify it, using the same transaction and no external calls.
VerifyReconciliation = Callable[[Session, UUID, JobAttempt, StepRun, RecoveryResolution], bool]


def entry_step(workflow: WorkflowDefinition, job: JobProgress) -> StepDefinition | None:
    """Replay the pinned route, including skips, instead of trusting the Job summary."""
    if [s.key for s in workflow.steps] != [s.key for s in job.steps]:
        raise ValueError("Workflow and State steps do not match")

    target = workflow.steps[0].key
    for index, (definition, saved) in enumerate(zip(workflow.steps, job.steps)):
        if saved.key != target:
            if saved.status != "skipped":
                raise ValueError("Saved Step does not match pinned route")
            continue
        if saved.status == "completed":
            target = workflow.resolve_transition(saved.key, saved.outcome)
            continue
        expected = "waiting" if job.status == "waiting" else "idle"
        if (job.status == "completed" or saved.status != expected
                or any(s.status != "idle" for s in job.steps[index + 1:])):
            raise ValueError("Job has no eligible Step on the pinned route")
        return definition

    if job.status != "completed" or target != "$completed" or job.outcome is not None:
        raise ValueError("Job completion does not match pinned route")
    return None


def check_history(
    session: Session, progress: StateData, workflows: dict[UUID, WorkflowDefinition],
    attempts: list[JobAttempt], runs: list[StepRun], outputs: list[JobOutput],
    entries: dict[UUID, StepDefinition | None], now: datetime,
    supports_retry: Callable[[str], bool] | None,
    verify_reconciliation: VerifyReconciliation | None,
) -> UUID | None:
    """Check selected results and any previous executions of the next idle Step."""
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
        if attempt.status == "yielded":
            if sum(r.status == "yielded" for r in own) != 1 or any(r.status == "failed" for r in own):
                raise ValueError("Invalid yielded JobAttempt")
            continue
        if (attempt.lease_expires_at > attempt.ended_at
                or (attempt.error_json or {}).get("code") != "lease_expired"):
            raise ValueError("Failed JobAttempt requires investigation")
        if attempt.recovery_json is None:
            # Expiry after a saved wait/completion only releases ownership.
            job = jobs[attempt.job_id]
            if ((sum(r.status == "yielded" for r in own) == 1 and all(r.status != "failed" for r in own)) or
                    (job.status == "completed" and own and all(r.status == "completed" for r in own))):
                continue
            raise ValueError("Missing recovery resolution")
        decision = RecoveryResolution.model_validate(attempt.recovery_json)
        if not attempt.ended_at <= decision.resolved_at <= now:
            raise ValueError("Invalid recovery resolution time")
        if decision.resolution == "expired_ownership_released":
            if any(run.status != "completed" for run in own):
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
                    or verify_reconciliation(session, progress.ticket.id, attempt, source, decision) is not True):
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
                policy = step.get_recovery_config()
                decision = retries[last.id]
                if (policy.policy == "manual" or sum(r.id in retries for r in history) > policy.max_retries
                        or (now - last.ended_at).total_seconds() < policy.retry_delay_seconds
                        or (policy.policy == "retry" and
                            (supports_retry is None or supports_retry(step.handler) is not True))
                        or (policy.policy == "reconcile" and decision.reconciliation_ticket_id is None)):
                    raise ValueError("Step retry is not permitted")
                continue

            status = "completed" if last.id in confirmed else last.status
            if (last.id != saved.step_run_id or status != {"waiting": "yielded", "completed": "completed"}.get(saved.status)
                    or (last.id not in confirmed and last.outcome != saved.outcome)):
                raise ValueError("Selected StepRun does not match State")

    _check_outputs(progress, workflows, owners, by_id, confirmed, outputs)
    return reserved_wait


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


def check_wait_response(
    session: Session, ticket_id: UUID, step: StepDefinition, run_id: UUID,
    response_id: UUID, outputs: list[JobOutput],
) -> None:
    """Lock and check the persisted response. A notification alone grants no claim."""
    references = {row.key: row.value_json for row in outputs if row.type == "reference"}

    def matches(entity: str, record_id: UUID, key: str) -> bool:
        value = references.get(key, {})
        return value.get("entity") == entity and value.get("id") == str(record_id)

    if step.type == "input_request":
        requests = session.scalars(
            select(InputRequest).where(InputRequest.step_run_id == run_id)
            .order_by(InputRequest.id).limit(2).with_for_update().execution_options(populate_existing=True)
        ).all()
        request = requests[0] if len(requests) == 1 else None
        if (request and request.id == response_id and request.status == "responded"
                and isinstance(request.response_json, dict)
                and request.responded_at is not None
                and request.responded_at <= session.scalar(select(func.clock_timestamp()))
                and all(matches("InputRequest", response_id, d.key)
                        for d in step.outputs if d.entity == "InputRequest")):
            return
    elif step.type == "approval":
        approval = session.scalar(
            select(Approval).where(Approval.id == response_id, Approval.ticket_id == ticket_id,
                                   Approval.requested_by_step_run_id == run_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        if (approval and approval.decision in ("approved", "declined")
                and approval.target_type == "Quote" and matches("Quote", approval.target_id, "quote")
                and any(matches("Approval", response_id, d.key) for d in step.outputs if d.entity == "Approval")):
            quote = session.scalar(
                select(Quote).where(Quote.ticket_id == ticket_id).order_by(Quote.revision.desc())
                .limit(1).with_for_update().execution_options(populate_existing=True)
            )
            if (quote and quote.id == approval.target_id
                    and quote.status in ("offered", "accepted" if approval.decision == "approved" else "declined")
                    and approval.decided_at <= session.scalar(select(func.clock_timestamp()))
                    and all(expiry is None or approval.decided_at < expiry
                            for expiry in (approval.expires_at, quote.expires_at))):
                return
    elif step.type == "event" and step.handler == "await_payment" and matches("Payment", response_id, "payment"):
        payment = session.scalar(
            select(Payment).join(Appointment, Appointment.id == Payment.appointment_id)
            .where(Payment.id == response_id, Appointment.ticket_id == ticket_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        if (payment and matches("Appointment", payment.appointment_id, "appointment")
                and payment.status == "succeeded" and payment.purpose == "charge"
                and payment.provider_reference and payment.paid_at is not None
                and payment.paid_at <= session.scalar(select(func.clock_timestamp()))):
            return
    raise ValueError("No valid response for the selected wait")
