"""Unit tests for reconciliation findings; no database or provider access."""

from datetime import date, datetime, timedelta, timezone
from typing import get_args
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend_core.schemas.reconciliation import (
    ReconciliationEvidence,
    ReconciliationOutcome,
    ReconciliationResult,
)
from backend_core.schemas.workflow import StepResult


NOW = datetime(2026, 12, 23, 6, 0, tzinfo=timezone.utc)


def evidence_data(**updates):
    data = {
        "source": "provider",
        "operation_key": f"{uuid4()}:charge_customer",
        "reference": "payment_record:test_123",
        "observed_at": NOW,
    }
    data.update(updates)
    return data


def result_data(**updates):
    data = {
        "source_step_run_id": uuid4(),
        "reconciliation_step_run_id": uuid4(),
        "outcome": "unresolved",
    }
    data.update(updates)
    return data


def completed_result(**updates):
    data = {
        "outcome": "confirmed_completed",
        "evidence": [evidence_data()],
        "step_result": StepResult(
            status="completed", outcome="paid",
            outputs={"payment": {"entity": "Payment", "id": str(uuid4())}},
        ),
    }
    data.update(updates)
    return result_data(**data)


def test_reconciliation_outcome_vocabulary():
    assert set(get_args(ReconciliationOutcome)) == {
        "confirmed_completed", "confirmed_no_effect", "unresolved",
    }


@pytest.mark.parametrize("source", ["database", "provider"])
def test_evidence_round_trip(source):
    evidence = ReconciliationEvidence.model_validate(evidence_data(source=source))
    assert evidence.source == source
    assert evidence.observed_at.tzinfo == timezone.utc
    assert ReconciliationEvidence.model_validate(evidence.model_dump(mode="json")) == evidence
    assert ReconciliationEvidence.model_validate_json(evidence.model_dump_json()) == evidence


@pytest.mark.parametrize("observed_at", [
    NOW,
    NOW.isoformat(),
    "2026-12-23T06:00:00Z",
    NOW.astimezone(timezone(timedelta(hours=11))),
    "2026-12-23T17:00:00+11:00",
])
def test_observed_at_normalised_to_utc(observed_at):
    evidence = ReconciliationEvidence.model_validate(evidence_data(observed_at=observed_at))
    assert evidence.observed_at == NOW
    assert evidence.observed_at.tzinfo == timezone.utc
    assert evidence.model_dump(mode="json")["observed_at"] == "2026-12-23T06:00:00Z"


@pytest.mark.parametrize("observed_at", [
    NOW.replace(tzinfo=None), "2026-12-23T06:00:00", "2026-12-23", date(2026, 12, 23),
    "invalid", 1798000000, 1798000000.0, True, None,
])
def test_invalid_observed_at(observed_at):
    with pytest.raises(ValidationError, match="observed_at"):
        ReconciliationEvidence.model_validate(evidence_data(observed_at=observed_at))


@pytest.mark.parametrize("source", ["manual", "unknown", "PROVIDER", "", None, 1])
def test_invalid_evidence_source(source):
    with pytest.raises(ValidationError, match="source"):
        ReconciliationEvidence.model_validate(evidence_data(source=source))


@pytest.mark.parametrize("field", ["operation_key", "reference"])
@pytest.mark.parametrize("value", ["", "   ", " leading", "trailing ", None, 123, True, []])
def test_invalid_evidence_identifier(field, value):
    with pytest.raises(ValidationError, match=field):
        ReconciliationEvidence.model_validate(evidence_data(**{field: value}))


@pytest.mark.parametrize("field", ["source", "operation_key", "reference", "observed_at"])
def test_required_evidence_field(field):
    data = evidence_data()
    del data[field]
    with pytest.raises(ValidationError, match=field):
        ReconciliationEvidence.model_validate(data)


def test_evidence_rejects_extra_fields():
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ReconciliationEvidence.model_validate(evidence_data(raw_payload={"data": "unused"}))


@pytest.mark.parametrize("outcome,has_evidence", [
    ("confirmed_completed", True),
    ("confirmed_no_effect", True),
    ("unresolved", True),
    ("unresolved", False),
])
def test_result_round_trip(outcome, has_evidence):
    data = result_data(outcome=outcome)
    if has_evidence:
        data["evidence"] = [evidence_data(source="database"), evidence_data()]
    if outcome == "confirmed_completed":
        data["step_result"] = StepResult(status="completed", outcome="paid", outputs={"amount": 120})
    result = ReconciliationResult.model_validate(data)
    assert result.source_step_run_id == data["source_step_run_id"]
    assert result.reconciliation_step_run_id == data["reconciliation_step_run_id"]
    assert result.outcome == outcome
    assert len(result.evidence) == (2 if has_evidence else 0)
    assert result.step_result == data.get("step_result")
    assert ReconciliationResult.model_validate(result.model_dump(mode="json")) == result
    assert ReconciliationResult.model_validate_json(result.model_dump_json()) == result


def test_completed_result_can_reconstruct_business_decline():
    # Confirmed completion means a verified business result, not necessarily
    # a favourable business outcome (e.g. a provider's definitive decline).
    result = ReconciliationResult.model_validate(completed_result(
        step_result=StepResult(status="completed", outcome="declined"),
    ))
    assert result.step_result.outcome == "declined"


@pytest.mark.parametrize("field", ["source_step_run_id", "reconciliation_step_run_id", "outcome"])
def test_required_result_field(field):
    data = result_data()
    del data[field]
    with pytest.raises(ValidationError, match=field):
        ReconciliationResult.model_validate(data)


@pytest.mark.parametrize("field", ["source_step_run_id", "reconciliation_step_run_id"])
@pytest.mark.parametrize("value", [None, "invalid", "", 123, True])
def test_invalid_step_run_id(field, value):
    with pytest.raises(ValidationError, match=field):
        ReconciliationResult.model_validate(result_data(**{field: value}))


def test_same_step_run_id_rejected_even_with_different_representation():
    source = uuid4()
    with pytest.raises(ValidationError, match="must be different"):
        ReconciliationResult.model_validate(result_data(
            source_step_run_id=source, reconciliation_step_run_id=str(source),
        ))


@pytest.mark.parametrize("outcome", ["confirmed_not_executed", "completed", "failed", "retry", "", None, 1])
def test_invalid_outcome(outcome):
    with pytest.raises(ValidationError, match="outcome"):
        ReconciliationResult.model_validate(result_data(outcome=outcome))


@pytest.mark.parametrize("outcome", ["confirmed_completed", "confirmed_no_effect"])
@pytest.mark.parametrize("supply_empty", [True, False], ids=["empty", "omitted"])
def test_confirmed_outcomes_require_evidence(outcome, supply_empty):
    data = result_data(outcome=outcome)
    if outcome == "confirmed_completed":
        data["step_result"] = StepResult(status="completed")
    if supply_empty:
        data["evidence"] = []
    with pytest.raises(ValidationError, match="require evidence"):
        ReconciliationResult.model_validate(data)


@pytest.mark.parametrize("value", [None, {}, "invalid", [None], ["invalid"], [evidence_data(source="bad")]])
def test_invalid_evidence_list(value):
    with pytest.raises(ValidationError, match="evidence"):
        ReconciliationResult.model_validate(result_data(evidence=value))


@pytest.mark.parametrize("step_result", [None, StepResult(status="waiting"), StepResult(status="failed")])
def test_confirmed_completed_requires_completed_result(step_result):
    with pytest.raises(ValidationError, match="requires a completed StepResult"):
        ReconciliationResult.model_validate(completed_result(step_result=step_result))


@pytest.mark.parametrize("outcome", ["confirmed_no_effect", "unresolved"])
@pytest.mark.parametrize("status", ["completed", "waiting", "failed"])
def test_other_outcomes_cannot_publish_step_result(outcome, status):
    with pytest.raises(ValidationError, match="only allowed for confirmed_completed"):
        ReconciliationResult.model_validate(result_data(
            outcome=outcome, evidence=[evidence_data()], step_result=StepResult(status=status),
        ))


@pytest.mark.parametrize("field", ["retry_authorised", "clear_block", "error", "status"])
def test_result_rejects_extra_fields(field):
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ReconciliationResult.model_validate(result_data(**{field: True}))


@pytest.mark.parametrize("step_result", [
    {"status": "completed", "outcome": "invalid-key"},
    {"status": "unknown"},
    {"status": "waiting", "outcome": "paid"},
    StepResult(status="completed").model_copy(update={"outcome": "invalid-key"}),
    StepResult(status="completed").model_copy(update={"status": "unknown"}),
    StepResult.model_construct(status="waiting", outcome="paid"),
])
def test_reconstructed_result_revalidated(step_result):
    with pytest.raises(ValidationError, match="step_result"):
        ReconciliationResult.model_validate(completed_result(step_result=step_result))


@pytest.mark.parametrize("output", [
    float("nan"), float("inf"), float("-inf"), {1: "value"}, (1, 2), {1, 2},
    uuid4(), NOW, b"bytes", object(), {"nested": [float("nan")]},
    StepResult(status="completed"),
], ids=["nan", "inf", "negative_inf", "integer_key", "tuple", "set", "uuid", "datetime",
        "bytes", "object", "nested_nan", "nested_model"])
def test_invalid_reconstructed_outputs(output):
    with pytest.raises(ValidationError, match="JSON-compatible"):
        ReconciliationResult.model_validate(completed_result(
            step_result=StepResult(status="completed", outputs={"value": output}),
        ))


def test_reconstructed_outputs_preserve_valid_json_without_aliasing():
    outputs = {"value": {"nested": [True, None, 1, 1.5, "text", {"ref": "a"}]}}
    handler_result = StepResult(status="completed", outputs=outputs)
    evidence = ReconciliationEvidence.model_validate(evidence_data())
    source_evidence = [evidence]
    result = ReconciliationResult.model_validate(completed_result(
        step_result=handler_result, evidence=source_evidence,
    ))
    assert result.step_result == handler_result
    source_evidence.clear()
    handler_result.outputs["value"]["nested"][-1]["ref"] = "changed"
    handler_result.status = "failed"
    assert len(result.evidence) == 1
    assert result.step_result.status == "completed"
    assert result.step_result.outputs["value"]["nested"][-1] == {"ref": "a"}


def test_evidence_instance_is_revalidated():
    invalid = ReconciliationEvidence.model_validate(evidence_data()).model_copy(update={"reference": " "})
    with pytest.raises(ValidationError, match="reference"):
        ReconciliationResult.model_validate(result_data(evidence=[invalid]))


def test_result_model_copy_is_revalidated():
    invalid = ReconciliationResult.model_validate(result_data()).model_copy(update={"outcome": "confirmed_no_effect"})
    with pytest.raises(ValidationError, match="require evidence"):
        ReconciliationResult.model_validate(invalid)


def test_result_nested_mutation_is_revalidated():
    result = ReconciliationResult.model_validate(completed_result())
    result.step_result.outputs["payment"] = float("nan")
    with pytest.raises(ValidationError, match="JSON-compatible"):
        ReconciliationResult.model_validate(result)


def test_result_evidence_list_mutation_is_revalidated():
    result = ReconciliationResult.model_validate(completed_result())
    result.evidence.clear()
    with pytest.raises(ValidationError, match="require evidence"):
        ReconciliationResult.model_validate(result)


@pytest.mark.parametrize("model,field,value", [
    (ReconciliationEvidence, "reference", "new"),
    (ReconciliationResult, "outcome", "confirmed_no_effect"),
])
def test_top_level_contracts_are_frozen(model, field, value):
    instance = model.model_validate(evidence_data() if model is ReconciliationEvidence else result_data())
    with pytest.raises(ValidationError, match="frozen"):
        setattr(instance, field, value)


def test_default_evidence_lists_are_independent():
    first = ReconciliationResult.model_validate(result_data())
    second = ReconciliationResult.model_validate(result_data())
    first.evidence.append(ReconciliationEvidence.model_validate(evidence_data()))
    assert second.evidence == []
