import json
from copy import deepcopy
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import JsonValue, TypeAdapter
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend_core.db.models.job import Job
from backend_core.db.models.job_attempt import JobAttempt
from backend_core.db.models.job_output import JobOutput
from backend_core.db.models.step_run import StepRun
from backend_core.schemas.workflow import StepOutput, StepResult

if TYPE_CHECKING:
    from .step_run import StagedStepRun


JSON_VALUE_ADAPTER = TypeAdapter(JsonValue)


class JobOutputRepository:
    """Stages new or reused outputs in the Step finalisation transaction."""

    def __init__(self, session: Session):
        self._session = session

    def stage_outputs(
        self,
        staged: "StagedStepRun",
    ) -> dict[str, UUID]:
        """Return output selections for this Step, without updating State.

        Must be called with the same session and transaction as
        _stage_step_run_finalisation(). The caller must roll back on error
        and must not commit until State progress is updated.
        """
        session = self._session

        if not session.in_transaction():
            raise RuntimeError("An active transaction is required")

        job = staged.state_data.jobs[staged.job_index]
        progress = job.steps[staged.step_index]
        step = staged.step_definition
        run = staged.step_run
        result = StepResult.model_validate(
            staged.result.model_dump(mode="python")
        )

        expected_run_status = {
            "completed": "completed",
            "waiting": "yielded",
            "failed": "failed",
        }[result.status]

        if (
            progress.status != "running"
            or progress.step_run_id != run.id
            or progress.key != step.key
            or run.step_key != step.key
            or run.status != expected_run_status
            or run.ended_at is None
            or run.outcome != result.outcome
        ):
            raise ValueError("Invalid staged StepRun")

        if result.status == "failed":
            if result.outputs:
                raise ValueError("Failed steps cannot produce outputs")
            return {}

        return self._stage_values(staged, result)

    def stage_confirmed_outputs(self, staged: "StagedStepRun") -> dict[str, UUID]:
        """Reuse only exact prior publications from this locked, interrupted run."""
        rows = self._session.scalars(select(JobOutput).where(
            JobOutput.produced_by_step_run_id == staged.step_run.id,
        ).with_for_update().execution_options(populate_existing=True)).all()
        existing = {row.key: row for row in rows}
        if len(existing) != len(rows) or existing.keys() - staged.result.outputs.keys():
            raise ValueError("Conflicting outputs for interrupted Step")
        return self._stage_values(staged, staged.result, existing)

    def _stage_values(
        self, staged: "StagedStepRun", result: StepResult, existing: dict[str, JobOutput] | None = None,
    ) -> dict[str, UUID]:
        session = self._session
        job = staged.state_data.jobs[staged.job_index]
        step, run = staged.step_definition, staged.step_run
        definitions = {item.key: item for item in step.outputs}

        if result.status == "completed":
            for definition in step.outputs:
                if definition.required and definition.key not in result.outputs:
                    raise ValueError(
                        f"Required output is missing: {definition.key}"
                    )

        selected: dict[str, UUID] = {}
        pending: dict[str, JobOutput] = {}

        # Validate all output selections before adding new rows.
        for key, value in result.outputs.items():
            definition = definitions.get(key)
            if definition is None:
                raise ValueError(f"Undeclared output: {key}")

            value_identity = self._json_identity(value)
            self.validate_reference_shape(definition, value)
            if existing and key in existing:
                row = existing[key]
                if (row.job_id != job.id or row.type != definition.type
                        or self._json_identity(row.value_json) != value_identity):
                    raise ValueError("Conflicting output for interrupted Step")
                selected[key] = row.id
                continue
            previous_id = staged.state_data.outputs.get(key)

            if previous_id is not None:
                previous, producer = self._load_previous_output(
                    staged, key, previous_id
                )

                # Reuse only an identical output selected from a previous
                # yielded execution of the same logical Step in this Job.
                if (
                    previous.job_id == job.id
                    and producer.step_key == step.key
                    and producer.status == "yielded"
                    and producer.job_attempt_id != run.job_attempt_id
                    and previous.type == definition.type
                    and self._json_identity(previous.value_json) == value_identity
                ):
                    selected[key] = previous.id
                    continue

            pending[key] = JobOutput(
                job_id=job.id,
                produced_by_step_run_id=run.id,
                key=key,
                type=definition.type,
                value_json=deepcopy(value),
            )

        if pending:
            session.add_all(list(pending.values()))
            session.flush()

            for key, output in pending.items():
                if output.id is None:
                    raise RuntimeError("JobOutput ID was not assigned")
                selected[key] = output.id

        return selected

    def _load_previous_output(
        self,
        staged: "StagedStepRun",
        key: str,
        output_id: UUID,
    ) -> tuple[JobOutput, StepRun]:
        session = self._session
        previous = session.get(JobOutput, output_id, populate_existing=True)

        if previous is None:
            raise LookupError(f"JobOutput not found: {output_id}")

        if previous.id != output_id or previous.key != key:
            raise ValueError("JobOutput ID or key mismatch")

        allowed_jobs = {
            job.id: job
            for job in staged.state_data.jobs[:staged.job_index + 1]
        }

        if previous.job_id not in allowed_jobs:
            raise ValueError("JobOutput does not belong to current or earlier Job")

        owner = session.get(Job, previous.job_id, populate_existing=True)
        if (
            owner is None
            or owner.id != previous.job_id
            or owner.ticket_id != staged.state_data.ticket.id
        ):
            raise ValueError("JobOutput Ticket ownership mismatch")

        if previous.produced_by_step_run_id == staged.step_run.id:
            raise ValueError("JobOutput already points to current StepRun")

        producer = session.get(
            StepRun, previous.produced_by_step_run_id, populate_existing=True
        )
        if (
            producer is None
            or producer.id != previous.produced_by_step_run_id
            or producer.status not in ("completed", "yielded", "failed")
            or producer.ended_at is None
            or producer.step_key not in {
                item.key for item in allowed_jobs[previous.job_id].steps
            }
        ):
            raise ValueError("Invalid JobOutput producing StepRun")

        attempt = session.get(
            JobAttempt, producer.job_attempt_id, populate_existing=True
        )
        if (
            attempt is None
            or attempt.id != producer.job_attempt_id
            or attempt.job_id != previous.job_id
        ):
            raise ValueError("JobOutput producer Job mismatch")

        if producer.status == "failed":
            from backend_core.schemas.recovery_resolution import RecoveryResolution
            from .reconciliation import ReconciliationRepository

            if not getattr(attempt, "recovery_json", None):
                raise ValueError("Invalid JobOutput producing StepRun")
            decision = RecoveryResolution.model_validate(attempt.recovery_json)
            if decision.resolution != "confirmed_completed" or not ReconciliationRepository.verify_saved(
                session, owner.ticket_id, attempt, producer, decision,
            ):
                raise ValueError("Unverified JobOutput producer")
        return previous, producer

    @staticmethod
    def validate_reference_shape(definition: StepOutput, value: Any) -> None:
        # Defence in depth: StepExecutor also validates these shapes.
        # Existence and business scope checks belong to the entity/file layer.
        if definition.type == "reference":
            if (
                not isinstance(value, dict)
                or value.get("entity") != definition.entity
                or not isinstance(value.get("id"), str)
            ):
                raise ValueError(f"{definition.key}: invalid reference output")
            try:
                UUID(value["id"])
            except ValueError as error:
                raise ValueError(
                    f"{definition.key}: invalid reference output ID"
                ) from error

        elif definition.type == "file":
            if not isinstance(value, dict) or any(
                not isinstance(value.get(key), str) or not value[key].strip()
                for key in ("bucket", "path")
            ):
                raise ValueError(f"{definition.key}: invalid file output")

    @staticmethod
    def _json_identity(value: Any) -> str:
        """Compare JSON values without Python's True == 1 ambiguity."""
        try:
            JSON_VALUE_ADAPTER.validate_python(value, strict=True)
            return json.dumps(value, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError("JobOutput must be JSON-compatible") from error
