"""Unit tests for the shared execution diagnostic contract."""

import json

import pytest
from pydantic import ValidationError

from backend_core.schemas.errors import ErrorData


@pytest.mark.parametrize(
    "code",
    [
        "handler_error",
        "lease_expired",
        "invalid_output",
        "execution_timeout",
        "external_result_unknown",
        "database_error",
        "future_provider_error_v2",
    ],
)
def test_valid_error_code(code):
    error = ErrorData(code=code, message="Execution did not complete normally.")
    assert error.code == code
    assert error.message == "Execution did not complete normally."


def test_json_round_trip():
    error = ErrorData(
        code="external_result_unknown",
        message="The provider response was not received.",
    )
    payload = error.model_dump(mode="json")
    assert payload == {
        "code": "external_result_unknown",
        "message": "The provider response was not received.",
    }
    assert ErrorData.model_validate(json.loads(json.dumps(payload))) == error
    assert ErrorData.model_validate_json(error.model_dump_json()) == error


def test_message_whitespace_normalisation():
    error = ErrorData(code="handler_error", message="  Execution failed. \n")
    assert error.message == "Execution failed."


@pytest.mark.parametrize(
    "code",
    [
        "",
        " ",
        "API_TIMEOUT",
        "handler-error",
        "handler error",
        "_handler_error",
        "handler_error_",
        "handler__error",
        "1handler_error",
        " handler_error",
        "handler_error\n",
        "a" * 101,
        None,
        123,
    ],
)
def test_invalid_error_code(code):
    with pytest.raises(ValidationError, match="code"):
        ErrorData(code=code, message="Execution failed.")


@pytest.mark.parametrize("message", ["", " \n\t ", None, 123, "x" * 2001])
def test_invalid_error_message(message):
    with pytest.raises(ValidationError, match="message"):
        ErrorData(code="handler_error", message=message)


@pytest.mark.parametrize("missing", ["code", "message"])
def test_required_fields(missing):
    payload = {"code": "handler_error", "message": "Execution failed."}
    del payload[missing]
    with pytest.raises(ValidationError, match=missing):
        ErrorData.model_validate(payload)


@pytest.mark.parametrize(
    "extra",
    [
        {"retryable": True},
        {"status": "failed"},
        {"reason_code": "handler_error"},
        {"policy": "retry"},
    ],
)
def test_no_extra_fields(extra):
    # Diagnostics neither repeat lifecycle status nor prescribe recovery.
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ErrorData.model_validate({
            "code": "handler_error",
            "message": "Execution failed.",
            **extra,
        })


@pytest.mark.parametrize("payload", [None, [], "handler_error", 123])
def test_error_data_requires_object(payload):
    with pytest.raises(ValidationError):
        ErrorData.model_validate(payload)


def test_length_boundaries():
    code = "a" * 100
    message = "x" * 2000
    error = ErrorData(code=code, message=message)
    assert error.code == code
    assert error.message == message
