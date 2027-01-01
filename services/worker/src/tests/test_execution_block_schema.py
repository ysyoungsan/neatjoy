"""ExecutionBlock schema tests; no State or database records are required."""

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from backend_core.schemas.errors import ErrorData
from backend_core.schemas.execution_block import ExecutionBlock
from backend_core.schemas.recovery import RecoveryConfig


@pytest.fixture
def block_data():
    return {
        "id": str(uuid4()),
        "job_id": str(uuid4()),
        "step_key": "charge_customer",
        "source_step_run_id": str(uuid4()),
        "error": {
            "code": "external_result_unknown",
            "message": "Payment result cannot be confirmed.",
        },
        "policy": "reconcile",
        "created_at": "2026-12-23T02:00:00Z",
    }


def test_reconciliation_block_round_trip(block_data):
    block = ExecutionBlock.model_validate(block_data)
    assert isinstance(block.id, UUID)
    assert isinstance(block.job_id, UUID)
    assert isinstance(block.source_step_run_id, UUID)
    assert isinstance(block.error, ErrorData)
    assert block.error.code == "external_result_unknown"
    assert block.policy == "reconcile"
    assert block.created_at == datetime(2026, 12, 23, 2, tzinfo=timezone.utc)
    saved = block.model_dump(mode="json")
    assert saved == block_data
    assert ExecutionBlock.model_validate(saved) == block
    assert ExecutionBlock.model_validate_json(block.model_dump_json()) == block


@pytest.mark.parametrize("scope", ["ticket", "job", "step", "run"])
def test_manual_block_scopes(block_data, scope):
    # Quarantine, exhausted dispatch budget, missing StepRun, or a known run.
    block_data["policy"] = "manual"
    if scope == "ticket":
        block_data["error"] = {
            "code": "invalid_state", "message": "State is invalid or missing."
        }
        block_data.pop("job_id")
    if scope in ("ticket", "job"):
        block_data.pop("step_key")
    if scope != "run":
        block_data.pop("source_step_run_id")
    block = ExecutionBlock.model_validate(block_data)
    assert (block.job_id is not None) == (scope != "ticket")
    assert (block.step_key is not None) == (scope in ("step", "run"))
    assert (block.source_step_run_id is not None) == (scope == "run")
    assert block.policy == "manual"
    assert ExecutionBlock.model_validate(block.model_dump(mode="json")) == block


def test_default_manual_ticket_quarantine():
    block = ExecutionBlock(
        error=ErrorData(code="invalid_state", message="State cannot be validated."),
        created_at=datetime(2026, 12, 23, 2, tzinfo=timezone.utc),
    )
    assert block.policy == "manual"
    assert block.id is None
    assert block.job_id is block.step_key is block.source_step_run_id is None


@pytest.mark.parametrize(
    "missing, message",
    [
        (("job_id", "source_step_run_id"), "step_key requires job_id"),
        (("job_id", "step_key"), "source_step_run_id requires"),
        (("step_key",), "source_step_run_id requires"),
        (("job_id",), "step_key requires job_id"),
    ],
)
def test_invalid_scope(block_data, missing, message):
    block_data["policy"] = "manual"
    for field in missing:
        block_data.pop(field)
    with pytest.raises(ValidationError, match=message):
        ExecutionBlock.model_validate(block_data)


@pytest.mark.parametrize(
    "missing",
    [("job_id", "step_key", "source_step_run_id"),
     ("step_key", "source_step_run_id"), ("source_step_run_id",)],
    ids=["ticket_only", "job_only", "step_without_run"],
)
def test_reconciliation_requires_full_source(block_data, missing):
    for field in missing:
        block_data[field] = None
    with pytest.raises(ValidationError, match="Reconcile policy requires"):
        ExecutionBlock.model_validate(block_data)


def test_exhausted_retry_budget_requires_manual_block(block_data):
    # The pinned Workflow policy remains retry; the block's required
    # resolution policy is manual and does not grant a new execution budget.
    pinned = RecoveryConfig(policy="retry", max_retries=3)
    block_data["error"] = {"code": "retry_budget_exhausted", "message": "No retries remain."}
    # The service chooses manual once the budget is exhausted. The block
    # contract validates shape, not a current budget or effect safety.
    block_data["policy"] = "manual"
    assert ExecutionBlock.model_validate(block_data).policy == "manual"
    assert pinned.policy == "retry" and pinned.max_retries == 3


@pytest.mark.parametrize("policy", ["automatic", "failed", "RECONCILE", "", None, 1])
def test_invalid_block_policy(block_data, policy):
    block_data["policy"] = policy
    with pytest.raises(ValidationError, match="policy"):
        ExecutionBlock.model_validate(block_data)


@pytest.mark.parametrize("field", ["id", "job_id", "source_step_run_id"])
@pytest.mark.parametrize("value", ["invalid", "", 123, True])
def test_invalid_reference_ids(block_data, field, value):
    block_data[field] = value
    with pytest.raises(ValidationError, match=field):
        ExecutionBlock.model_validate(block_data)


@pytest.mark.parametrize("value", ["", "charge-customer", "1step", " charge_customer", 1])
def test_invalid_step_key(block_data, value):
    block_data["step_key"] = value
    with pytest.raises(ValidationError, match="step_key"):
        ExecutionBlock.model_validate(block_data)


@pytest.mark.parametrize("field", ["error", "created_at"])
def test_required_fields(block_data, field):
    block_data.pop(field)
    with pytest.raises(ValidationError, match=field):
        ExecutionBlock.model_validate(block_data)


@pytest.mark.parametrize(
    "error",
    [None, "error", {}, {"code": "lease_expired"},
     {"code": "API_TIMEOUT", "message": "Timeout"},
     {"code": "lease_expired", "message": " "},
     {"code": "lease_expired", "message": "Expired", "retryable": True}],
)
def test_invalid_error_data(block_data, error):
    block_data["error"] = error
    with pytest.raises(ValidationError, match="error"):
        ExecutionBlock.model_validate(block_data)


@pytest.mark.parametrize(
    "value",
    [None, 1797991200, 1797991200.0, True, "1797991200", "invalid", "2026-12-23",
     "2026-12-23T02:00:00", datetime(2026, 12, 23, 2)],
)
def test_invalid_created_at(block_data, value):
    block_data["created_at"] = value
    with pytest.raises(ValidationError, match="created_at"):
        ExecutionBlock.model_validate(block_data)


@pytest.mark.parametrize(
    "value",
    ["2026-12-23T13:00:00+11:00",
     datetime(2026, 12, 23, 13, tzinfo=timezone(timedelta(hours=11)))],
)
def test_created_at_normalised_to_utc(block_data, value):
    block_data["created_at"] = value
    block = ExecutionBlock.model_validate(block_data)
    assert block.created_at.tzinfo == timezone.utc
    assert block.model_dump(mode="json")["created_at"] == "2026-12-23T02:00:00Z"


@pytest.mark.parametrize("policy", ["retry", "reconcile", "manual"])
@pytest.mark.parametrize("seconds", [0, 30])
def test_not_before_round_trip(block_data, policy, seconds):
    block_data.update(policy=policy, not_before=f"2026-12-23T13:00:{seconds:02d}+11:00")
    block = ExecutionBlock.model_validate(block_data)
    assert block.not_before == block.created_at + timedelta(seconds=seconds)
    saved = block.model_dump(mode="json")
    assert saved["not_before"] == f"2026-12-23T02:00:{seconds:02d}Z"
    assert ExecutionBlock.model_validate(saved) == block
    assert ExecutionBlock.model_validate_json(block.model_dump_json()) == block


def test_no_delay_preserves_legacy_json(block_data):
    original = ExecutionBlock.model_validate(block_data)
    assert original.not_before is None
    assert original.model_dump(mode="json") == block_data
    assert ExecutionBlock(**block_data, not_before=None).model_dump(mode="json") == block_data


@pytest.mark.parametrize("value", [
    "2026-12-23T12:59:59+11:00", "2026-12-23T02:00:00", "2026-12-23",
    "invalid", "1797991200", 1797991200, True, datetime(2026, 12, 23, 2),
])
def test_invalid_not_before(block_data, value):
    with pytest.raises(ValidationError, match="not_before"):
        ExecutionBlock(**block_data, not_before=value)


@pytest.mark.parametrize("field", ["status", "retryable", "retry_count", "reason_code", "state_data"])
def test_unknown_fields_not_allowed(block_data, field):
    block_data[field] = True
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ExecutionBlock.model_validate(block_data)


def test_block_cannot_be_reassigned(block_data):
    block = ExecutionBlock.model_validate(block_data)
    with pytest.raises(ValidationError, match="frozen"):
        block.policy = "retry"


def test_invalid_copied_block_is_revalidated(block_data):
    block = ExecutionBlock.model_validate(block_data)
    invalid = block.model_copy(update={"policy": "retry", "id": None})
    with pytest.raises(ValidationError, match="Retry policy requires an execution block id"):
        ExecutionBlock.model_validate(invalid)


def test_nested_error_is_revalidated_and_copied(block_data):
    original = ErrorData.model_validate(block_data["error"])
    block_data["error"] = original
    block = ExecutionBlock.model_validate(block_data)
    assert block.error == original
    assert block.error is not original
    original.message = "Changed after creating block"
    assert block.error.message == "Payment result cannot be confirmed."
    block_data["error"] = original.model_copy(update={"code": "BAD"})
    with pytest.raises(ValidationError, match="code"):
        ExecutionBlock.model_validate(block_data)


def test_mutated_nested_error_rejected_before_persistence(block_data):
    block = ExecutionBlock.model_validate(block_data)
    # Frozen Pydantic models are shallow; always revalidate at the boundary.
    block.error.message = " "
    with pytest.raises(ValidationError, match="message"):
        ExecutionBlock.model_validate(block)


@pytest.mark.parametrize("policy", ["manual", "reconcile"])
@pytest.mark.parametrize("id_present", [False, True], ids=["legacy_missing", "explicit_null"])
def test_legacy_block_has_no_generated_identity(block_data, policy, id_present):
    block_data["policy"] = policy
    block_data.pop("id")
    if id_present:
        block_data["id"] = None
    block = ExecutionBlock.model_validate(block_data)
    assert block.id is None
    assert ExecutionBlock.model_validate(block_data) == block
    assert ExecutionBlock.model_validate(block.model_dump(mode="json")) == block


@pytest.mark.parametrize("source_present", [False, True], ids=["claim_retry", "step_retry"])
def test_retry_block_round_trip(block_data, source_present):
    block_data["policy"] = "retry"
    if not source_present:
        block_data["source_step_run_id"] = None
    block = ExecutionBlock.model_validate(block_data)
    assert block.policy == "retry"
    assert block.id == UUID(block_data["id"])
    assert (block.source_step_run_id is not None) == source_present
    assert block.model_dump(mode="json") == block_data


@pytest.mark.parametrize("id_present", [False, True])
def test_retry_requires_identity(block_data, id_present):
    block_data["policy"] = "retry"
    block_data.pop("id")
    if id_present:
        block_data["id"] = None
    with pytest.raises(ValidationError, match="Retry policy requires an execution block id"):
        ExecutionBlock.model_validate(block_data)


@pytest.mark.parametrize("missing", [("job_id", "step_key"), ("step_key",)])
def test_retry_requires_job_and_step(block_data, missing):
    block_data["policy"] = "retry"
    block_data["source_step_run_id"] = None
    for field in missing:
        block_data[field] = None
    with pytest.raises(ValidationError, match="Retry policy requires job_id and step_key"):
        ExecutionBlock.model_validate(block_data)
