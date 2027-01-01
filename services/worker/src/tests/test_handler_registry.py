
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from handlers.registry import HandlerRegistry

from backend_core.schemas.workflow import StepResult


# Test 1: Register and resolve

def test_register_and_resolve():
    registry = HandlerRegistry()

    handler = Mock(
        return_value=StepResult(status="completed")
    )

    registry.register("validate_request", handler)

    resolved = registry.resolve("validate_request")

    assert resolved is handler

    # Resolving must not execute the handler.
    handler.assert_not_called()


# Test 2: Duplicate handler

def test_duplicate_handler():
    registry = HandlerRegistry()

    registry.register("validate_request", Mock())

    with pytest.raises(
        ValueError,
        match="Handler already registered",
    ):
        registry.register("validate_request", Mock())


# Test 3: Unknown handler

def test_unknown_handler():
    registry = HandlerRegistry()

    with pytest.raises(
        KeyError,
        match="Unknown handler",
    ):
        registry.resolve("unknown_handler")


# Test 4: Invalid handler key

def test_invalid_handler_key():
    registry = HandlerRegistry()

    with pytest.raises(ValidationError):
        registry.register("invalid-handler", Mock())


# Test 5: Non-callable handler

def test_non_callable_handler():
    registry = HandlerRegistry()

    with pytest.raises(
        TypeError,
        match="Handler must be callable",
    ):
        registry.register("validate_request", None)
