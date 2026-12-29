"""Findings from investigating an uncertain previous Step execution."""

import json
from datetime import datetime, timezone
from typing import Literal

from pydantic import (
    AwareDatetime,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    field_validator,
    model_validator,
)

from .state import RecordId
from .timestamps import UtcTimestamp
from .workflow import Contract, StepResult


# Findings, not lifecycle statuses or authorisations to execute.
ReconciliationOutcome = Literal[
    "confirmed_completed",
    "confirmed_no_effect",
    "unresolved",
]

_JSON_VALUE_ADAPTER = TypeAdapter(JsonValue)


RECONCILIATION_TYPE = "reconciliation"
RECONCILIATION_STEP = "reconcile_step"
RECONCILIATION_OUTPUT = "reconciliation_result"


class ReconciliationRequest(Contract):
    """The exact interruption to investigate and whoever first requested it."""

    source_ticket_id: RecordId
    source_job_id: RecordId
    source_job_attempt_id: RecordId
    source_step_run_id: RecordId
    execution_block_id: RecordId
    initiated_by: Literal["system", "owner"]
    owner_id: RecordId | None = None

    @model_validator(mode="after")
    def validate_initiator(self):
        if (self.initiated_by == "owner") != (self.owner_id is not None):
            raise ValueError("Only owner requests require an owner ID")
        return self


class ReconciliationEvidence(Contract):
    """A reference to evidence observed for an external or database operation.

    Store identifiers, not credentials, raw provider payloads or sensitive
    customer data. The recovery service must verify the actual evidence,
    its provenance, freshness and association with the original operation
    and request. A reference alone is not proof of an effect or its absence.
    """

    model_config = ConfigDict(frozen=True, revalidate_instances="always")

    source: Literal["database", "provider"]
    operation_key: str
    reference: str
    observed_at: AwareDatetime

    @field_validator("operation_key", "reference")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        # Do not silently change an operation identity or evidence reference.
        if not value.strip() or value != value.strip():
            raise ValueError("Identifier must be non-blank without surrounding whitespace")
        return value

    @field_validator("observed_at", mode="before")
    @classmethod
    def parse_observed_at(cls, value):
        # Support ISO datetime strings from JSONB without accepting epoch
        # numbers, dates without times, or implicit current timestamps.
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value)
            except ValueError as exc:
                raise ValueError("observed_at must be an ISO datetime") from exc
        if not isinstance(value, datetime):
            raise ValueError("observed_at must be a datetime or ISO datetime string")
        return value

    @field_validator("observed_at")
    @classmethod
    def normalise_observed_at(cls, value: datetime) -> datetime:
        return value.astimezone(timezone.utc)


class ReconciliationResult(Contract):
    """A finding about the original Step, produced by a distinct StepRun.

    confirmed_completed requires a complete reconstructed StepResult and
    supporting evidence. confirmed_no_effect means no effect occurred and
    none can still materialise from the original operation. unresolved
    covers inconclusive evidence, including partial or pending effects.

    This contract checks shape only. The service must independently verify
    the evidence, source lineage, pinned Workflow outcome/output rules,
    current lease and block, and any applicable recovery budgets. No result
    alone permits a retry, publication, or clearing an ExecutionBlock.
    A probe's technical execution failure is recorded separately as ErrorData.
    """

    model_config = ConfigDict(frozen=True, revalidate_instances="always")

    source_step_run_id: RecordId
    reconciliation_step_run_id: RecordId
    outcome: ReconciliationOutcome
    evidence: list[ReconciliationEvidence] = Field(default_factory=list)
    step_result: StepResult | None = None

    @field_validator("step_result", mode="before")
    @classmethod
    def revalidate_step_result(cls, value):
        # StepResult does not revalidate instances by default. Use raw
        # fields to avoid serialising arbitrary objects into valid-looking
        # JSON before validation. Pydantic then validates the full contract.
        if isinstance(value, StepResult):
            return dict(value)
        return value

    @field_validator("step_result")
    @classmethod
    def validate_step_outputs(cls, value: StepResult | None) -> StepResult | None:
        if value is None:
            return None

        # Match StepExecutor's JSON compatibility checks. The adapter also
        # produces independent containers, avoiding aliasing caller data.
        try:
            outputs = _JSON_VALUE_ADAPTER.validate_python(value.outputs, strict=True)
            json.dumps(outputs, allow_nan=False)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("Reconstructed StepResult outputs must be JSON-compatible") from exc

        return StepResult(status=value.status, outcome=value.outcome, outputs=outputs)

    @model_validator(mode="after")
    def validate_finding(self):
        if self.source_step_run_id == self.reconciliation_step_run_id:
            raise ValueError("Source and reconciliation StepRun IDs must be different")

        if self.outcome != "unresolved" and not self.evidence:
            raise ValueError("Confirmed reconciliation outcomes require evidence")

        if self.outcome == "confirmed_completed":
            if self.step_result is None or self.step_result.status != "completed":
                raise ValueError("confirmed_completed requires a completed StepResult")
        elif self.step_result is not None:
            raise ValueError("StepResult is only allowed for confirmed_completed")

        return self


class InvestigationRecord(Contract):
    """Private audit output on the investigation StepRun, separate from business outputs."""

    request: ReconciliationRequest
    source_version: int = Field(ge=1)
    disposition: Literal["applied", "unresolved", "unverified", "probe_failed", "retry_blocked"]
    finding: ReconciliationResult | None = None
    not_before: UtcTimestamp | None = None
