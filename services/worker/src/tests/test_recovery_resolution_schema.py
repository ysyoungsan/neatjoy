"""Validation and JSONB round trips for the final recovery decision."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from backend_core.schemas.recovery_resolution import RecoveryResolution


@pytest.fixture
def decision():
    return {
        "resolution": "expired_ownership_released",
        "resolved_at": "2026-12-20T10:10:00Z",
        "resolved_by": "system",
    }


@pytest.mark.parametrize(
    "resolution,source,ticket",
    [
        ("expired_ownership_released", False, False),
        ("step_retry_allowed", True, False),
        ("step_retry_allowed", True, True),
        ("confirmed_completed", True, True),
    ],
)
def test_resolution_round_trip(decision, resolution, source, ticket):
    decision["resolution"] = resolution
    if source:
        decision["source_step_run_id"] = str(uuid4())
    if ticket:
        decision["reconciliation_ticket_id"] = str(uuid4())

    result = RecoveryResolution.model_validate(decision)
    assert isinstance(result.source_step_run_id, UUID) == source
    assert isinstance(result.reconciliation_ticket_id, UUID) == ticket
    assert result.model_dump(mode="json") == decision
    assert RecoveryResolution.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize(
    "resolution,source,ticket",
    [
        ("expired_ownership_released", True, False),
        ("expired_ownership_released", False, True),
        ("expired_ownership_released", True, True),
        ("step_retry_allowed", False, False),
        ("step_retry_allowed", False, True),
        ("confirmed_completed", False, False),
        ("confirmed_completed", True, False),
        ("confirmed_completed", False, True),
    ],
)
def test_invalid_resolution_references(decision, resolution, source, ticket):
    decision["resolution"] = resolution
    if source:
        decision["source_step_run_id"] = uuid4()
    if ticket:
        decision["reconciliation_ticket_id"] = uuid4()
    with pytest.raises(ValidationError):
        RecoveryResolution.model_validate(decision)


@pytest.mark.parametrize("field", ["resolution", "resolved_at", "resolved_by"])
def test_required_fields(decision, field):
    del decision[field]
    with pytest.raises(ValidationError, match=field):
        RecoveryResolution.model_validate(decision)


@pytest.mark.parametrize(
    "field,value",
    [
        ("resolution", "unresolved"),
        ("resolution", "confirmed_no_effect"),
        ("resolution", "step_retry"),
        ("resolved_by", ""),
        ("resolved_by", "   "),
        ("resolved_by", 42),
        ("resolved_at", None),
        ("resolved_at", 1797761400),
        ("resolved_at", "2026-12-20T10:10:00"),
        ("resolved_at", datetime(2026, 12, 20)),
        ("source_step_run_id", "SR1"),
        ("reconciliation_ticket_id", "T2"),
        ("evidence", []),
    ],
)
def test_invalid_decision_fields(decision, field, value):
    decision[field] = value
    with pytest.raises(ValidationError, match=field):
        RecoveryResolution.model_validate(decision)


def test_resolution_uses_utc_and_revalidates_copies(decision):
    decision["resolved_at"] = "2026-12-20T21:10:00+11:00"
    result = RecoveryResolution.model_validate(decision)
    assert result.resolved_at == datetime(2026, 12, 20, 10, 10, tzinfo=timezone.utc)
    assert result.model_dump(mode="json")["resolved_at"] == "2026-12-20T10:10:00Z"
    with pytest.raises(ValidationError, match="frozen"):
        result.resolved_by = "owner"
    invalid = result.model_copy(update={"resolution": "confirmed_completed"})
    with pytest.raises(ValidationError, match="source_step_run_id"):
        RecoveryResolution.model_validate(invalid)
