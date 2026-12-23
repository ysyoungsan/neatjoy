"""Unit tests for pinned recovery policy; no database or handler execution."""

import pytest
from pydantic import ValidationError

from backend_core.schemas.recovery import RecoveryConfig, RecoveryPolicy
from typing import get_args


def test_policy_vocabulary():
    assert set(get_args(RecoveryPolicy)) == {"retry", "reconcile", "manual"}


@pytest.mark.parametrize(
    "data, expected",
    [
        ({}, ("manual", 0, 0)),
        ({"policy": "manual"}, ("manual", 0, 0)),
        ({"policy": "retry", "max_retries": 1}, ("retry", 1, 0)),
        ({"policy": "retry", "max_retries": 3, "retry_delay_seconds": 30},
         ("retry", 3, 30)),
        ({"policy": "reconcile"}, ("reconcile", 0, 0)),
        ({"policy": "reconcile", "max_retries": 1, "retry_delay_seconds": 30},
         ("reconcile", 1, 30)),
    ],
    ids=["default_manual", "manual", "immediate_retry", "delayed_retry",
         "reconcile_only", "reconcile_with_explicit_replay_budget"],
)
def test_valid_recovery_config(data, expected):
    config = RecoveryConfig.model_validate(data)
    assert (config.policy, config.max_retries, config.retry_delay_seconds) == expected
    assert RecoveryConfig.model_validate(config.model_dump(mode="json")) == config
    assert RecoveryConfig.model_validate_json(config.model_dump_json()) == config


@pytest.mark.parametrize("policy", ["automatic", "failed", "RETRY", "", None, 1])
def test_invalid_recovery_policy(policy):
    with pytest.raises(ValidationError, match="policy"):
        RecoveryConfig(policy=policy)


@pytest.mark.parametrize("field", ["max_retries", "retry_delay_seconds"])
@pytest.mark.parametrize("value", [-1, True, False, "3", 1.0, None])
def test_invalid_retry_number(field, value):
    data = {"policy": "retry", "max_retries": 3, "retry_delay_seconds": 30}
    data[field] = value
    with pytest.raises(ValidationError, match=field):
        RecoveryConfig.model_validate(data)


@pytest.mark.parametrize(
    "data, message",
    [
        ({"policy": "retry"}, "Retry policy requires"),
        ({"policy": "retry", "max_retries": 0}, "Retry policy requires"),
        ({"max_retries": 1}, "Manual policy"),
        ({"policy": "manual", "max_retries": 1}, "Manual policy"),
        ({"policy": "manual", "retry_delay_seconds": 30}, "must be zero"),
        ({"policy": "reconcile", "max_retries": 0, "retry_delay_seconds": 30},
         "must be zero"),
    ],
)
def test_invalid_policy_settings(data, message):
    with pytest.raises(ValidationError, match=message):
        RecoveryConfig.model_validate(data)


@pytest.mark.parametrize("field", ["retryable", "retry_count", "not_before", "reason_code"])
def test_recovery_config_forbids_runtime_metadata(field):
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        RecoveryConfig.model_validate({"policy": "manual", field: True})


def test_pinned_config_is_immutable():
    config = RecoveryConfig()
    with pytest.raises(ValidationError, match="frozen"):
        config.policy = "retry"


def test_model_copy_cannot_bypass_validation_at_boundary():
    invalid = RecoveryConfig().model_copy(update={"policy": "retry"})
    with pytest.raises(ValidationError, match="Retry policy requires"):
        RecoveryConfig.model_validate(invalid)
