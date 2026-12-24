"""Shape and lifecycle validation for durable recovery actions.

Database constraints, block matching, budget enforcement, immutable history
and atomic authorisation require separate repository/service tests.
"""

from datetime import date, datetime, timedelta, timezone
from typing import get_args
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend_core.schemas.recovery import RecoveryActionKind
from backend_core.schemas.recovery_action import RecoveryActionData


KINDS = get_args(RecoveryActionKind)
NOW = datetime(2026, 12, 24, tzinfo=timezone.utc)


def payload(kind="step_retry", phase="scheduled"):
    data = dict(
        id=uuid4(), job_id=uuid4(), kind=kind, step_key="generate_quote",
        execution_block_id=uuid4(), source_job_attempt_id=uuid4(),
        source_step_run_id=None if kind == "claim_retry" else uuid4(),
        created_at=NOW, not_before=NOW + timedelta(seconds=15),
    )
    if phase == "authorised":
        data.update(
            authorised_at=data["not_before"], target_job_attempt_id=uuid4(),
            target_step_run_id=None if kind == "claim_retry" else uuid4(),
        )
    elif phase == "cancelled":
        # Cancellation can occur before the scheduled due time.
        data["cancelled_at"] = NOW + timedelta(seconds=1)
    return data


def test_action_vocabulary_and_fields():
    assert set(KINDS) == {"claim_retry", "step_retry", "reconciliation"}
    assert set(RecoveryActionData.model_fields) == {
        "id", "job_id", "kind", "step_key", "execution_block_id",
        "source_job_attempt_id", "source_step_run_id", "target_job_attempt_id",
        "target_step_run_id", "created_at", "not_before", "authorised_at", "cancelled_at",
    }


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("phase", ["scheduled", "authorised", "cancelled"])
def test_valid_actions_round_trip(kind, phase):
    record = RecoveryActionData.model_validate(payload(kind, phase))
    assert record.kind == kind
    assert (record.authorised_at is not None) == (phase == "authorised")
    assert (record.cancelled_at is not None) == (phase == "cancelled")
    assert RecoveryActionData.model_validate(record.model_dump(mode="json")) == record
    assert RecoveryActionData.model_validate_json(record.model_dump_json()) == record


@pytest.mark.parametrize("kind", KINDS)
def test_immediate_authorisation(kind):
    data = payload(kind, "authorised")
    data.update(not_before=NOW, authorised_at=NOW)
    RecoveryActionData.model_validate(data)


@pytest.mark.parametrize("kind", KINDS)
def test_cancellation_at_creation(kind):
    data = payload(kind, "cancelled")
    data["cancelled_at"] = NOW
    RecoveryActionData.model_validate(data)


def test_utc_normalisation():
    offset = timezone(timedelta(hours=11))
    data = payload(phase="authorised")
    original = RecoveryActionData.model_validate(data)
    for field in ("created_at", "not_before", "authorised_at"):
        data[field] = data[field].astimezone(offset).isoformat()
    record = RecoveryActionData.model_validate(data)
    assert record == original
    assert all(getattr(record, field).tzinfo is timezone.utc
               for field in ("created_at", "not_before", "authorised_at"))
    data = payload(phase="cancelled")
    data["cancelled_at"] = data["cancelled_at"].astimezone(offset)
    assert RecoveryActionData.model_validate(data).cancelled_at.tzinfo is timezone.utc


@pytest.mark.parametrize("field", ["id", "job_id", "kind", "step_key", "execution_block_id",
                                    "source_job_attempt_id", "created_at", "not_before"])
def test_required_fields(field):
    data = payload()
    del data[field]
    with pytest.raises(ValidationError, match=field):
        RecoveryActionData.model_validate(data)


@pytest.mark.parametrize("kind", ["retry", "resume", "manual", "", None, 1])
def test_unknown_kind(kind):
    with pytest.raises(ValidationError, match="kind"):
        RecoveryActionData.model_validate(dict(payload(), kind=kind))


@pytest.mark.parametrize("field", ["id", "job_id", "execution_block_id", "source_job_attempt_id",
                                    "source_step_run_id", "target_job_attempt_id", "target_step_run_id"])
def test_invalid_uuid(field):
    data = payload(phase="authorised")
    data[field] = "not-a-uuid"
    with pytest.raises(ValidationError, match=field):
        RecoveryActionData.model_validate(data)


@pytest.mark.parametrize("key", ["", " ", "1step", "bad-key", "bad key", "a" * 101, 1])
def test_invalid_step_key(key):
    with pytest.raises(ValidationError, match="step_key"):
        RecoveryActionData.model_validate(dict(payload(), step_key=key))


def test_maximum_step_key_length():
    assert RecoveryActionData.model_validate(dict(payload(), step_key="a" * 100)).step_key == "a" * 100


@pytest.mark.parametrize("field,phase", [
    ("created_at", "scheduled"), ("not_before", "scheduled"),
    ("authorised_at", "authorised"), ("cancelled_at", "cancelled"),
])
@pytest.mark.parametrize("value", [NOW.replace(tzinfo=None), "2026-12-24T00:00:00",
                                   "2026-12-24", date(2026, 12, 24), 1798070400,
                                   "1798070400", True, "invalid"])
def test_reject_naive_or_non_datetime_values(field, phase, value):
    data = payload(phase=phase)
    data[field] = value
    with pytest.raises(ValidationError, match=field):
        RecoveryActionData.model_validate(data)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("phase", ["scheduled", "cancelled"])
@pytest.mark.parametrize("target", ["target_job_attempt_id", "target_step_run_id"])
def test_unauthorised_actions_cannot_have_targets(kind, phase, target):
    data = payload(kind, phase)
    data[target] = uuid4()
    with pytest.raises(ValidationError, match="Target execution IDs require authorised_at"):
        RecoveryActionData.model_validate(data)


@pytest.mark.parametrize("kind", KINDS)
def test_source_step_run_must_match_kind(kind):
    data = payload(kind)
    data["source_step_run_id"] = uuid4() if kind == "claim_retry" else None
    with pytest.raises(ValidationError, match="source_step_run_id"):
        RecoveryActionData.model_validate(data)


@pytest.mark.parametrize("kind", KINDS)
def test_target_step_run_must_match_kind(kind):
    data = payload(kind, "authorised")
    data["target_step_run_id"] = uuid4() if kind == "claim_retry" else None
    with pytest.raises(ValidationError, match="target_step_run_id"):
        RecoveryActionData.model_validate(data)


@pytest.mark.parametrize("kind", KINDS)
def test_authorised_action_requires_target_attempt(kind):
    data = payload(kind, "authorised")
    data["target_job_attempt_id"] = None
    with pytest.raises(ValidationError, match="target_job_attempt_id"):
        RecoveryActionData.model_validate(data)


@pytest.mark.parametrize("kind", KINDS)
def test_authorised_action_cannot_be_cancelled(kind):
    data = payload(kind, "authorised")
    data["cancelled_at"] = data["authorised_at"]
    with pytest.raises(ValidationError, match="both authorised and cancelled"):
        RecoveryActionData.model_validate(data)


@pytest.mark.parametrize("kind", KINDS)
def test_distinct_attempt_ids(kind):
    data = payload(kind, "authorised")
    data["target_job_attempt_id"] = data["source_job_attempt_id"]
    with pytest.raises(ValidationError, match="JobAttempt IDs must differ"):
        RecoveryActionData.model_validate(data)


@pytest.mark.parametrize("kind", ["step_retry", "reconciliation"])
def test_distinct_step_run_ids(kind):
    data = payload(kind, "authorised")
    data["target_step_run_id"] = data["source_step_run_id"]
    with pytest.raises(ValidationError, match="StepRun IDs must differ"):
        RecoveryActionData.model_validate(data)


@pytest.mark.parametrize("field,phase,value,message", [
    ("not_before", "scheduled", NOW - timedelta(microseconds=1), "not_before cannot precede"),
    ("authorised_at", "authorised", NOW + timedelta(seconds=14), "authorised_at cannot precede"),
    ("cancelled_at", "cancelled", NOW - timedelta(microseconds=1), "cancelled_at cannot precede"),
])
def test_invalid_timestamp_order(field, phase, value, message):
    data = payload(phase=phase)
    data[field] = value
    with pytest.raises(ValidationError, match=message):
        RecoveryActionData.model_validate(data)


@pytest.mark.parametrize("field", ["status", "retry_count", "max_retries", "scheduled_at", "completed_at"])
def test_no_duplicate_metadata(field):
    data = payload()
    data[field] = "unnecessary"
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        RecoveryActionData.model_validate(data)


def test_snapshot_is_frozen():
    record = RecoveryActionData.model_validate(payload())
    with pytest.raises(ValidationError, match="frozen"):
        record.cancelled_at = NOW


def test_revalidation_catches_invalid_model_copy():
    record = RecoveryActionData.model_validate(payload())
    invalid = record.model_copy(update={"target_job_attempt_id": uuid4()})
    with pytest.raises(ValidationError, match="Target execution IDs require authorised_at"):
        RecoveryActionData.model_validate(invalid)
