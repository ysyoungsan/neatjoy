"""Retry-safety metadata is explicitly declared, never inferred or executed."""

from unittest.mock import Mock

import pytest

from handlers.registry import HandlerRegistry


def test_existing_registration_defaults_to_not_retry_safe():
    registry = HandlerRegistry()
    handler = Mock()
    registry.register("validate_request", handler)
    assert registry.supports_retry("validate_request") is False
    assert registry.resolve("validate_request") is handler
    handler.assert_not_called()


@pytest.mark.parametrize("retry_safe", [True, False])
def test_explicit_retry_capability_is_read_without_executing_handler(retry_safe):
    registry = HandlerRegistry()
    handler = Mock()
    registry.register("validate_request", handler, retry_safe=retry_safe)
    assert registry.supports_retry("validate_request") is retry_safe
    assert registry.resolve("validate_request") is handler
    handler.assert_not_called()


def test_unknown_handler_is_not_retry_safe():
    registry = HandlerRegistry()
    assert registry.supports_retry("missing_handler") is False
    with pytest.raises(KeyError, match="Unknown handler"):
        registry.resolve("missing_handler")


def test_retry_capability_is_scoped_to_registration_not_callable():
    registry = HandlerRegistry()
    handler = Mock()
    registry.register("safe_handler", handler, retry_safe=True)
    registry.register("other_handler", handler)
    assert registry.supports_retry("safe_handler") is True
    assert registry.supports_retry("other_handler") is False
    handler.assert_not_called()


@pytest.mark.parametrize("retry_safe", [None, 0, 1, "true", "false", [], object()])
def test_retry_capability_requires_actual_bool(retry_safe):
    registry = HandlerRegistry()
    handler = Mock()
    with pytest.raises(TypeError, match="retry_safe must be a bool"):
        registry.register("validate_request", handler, retry_safe=retry_safe)
    assert registry.supports_retry("validate_request") is False
    with pytest.raises(KeyError):
        registry.resolve("validate_request")
    handler.assert_not_called()


@pytest.mark.parametrize("original", [True, False])
def test_duplicate_registration_cannot_change_retry_safety(original):
    registry = HandlerRegistry()
    first, second = Mock(), Mock()
    registry.register("validate_request", first, retry_safe=original)
    with pytest.raises(ValueError, match="Handler already registered"):
        registry.register("validate_request", second, retry_safe=not original)
    assert registry.resolve("validate_request") is first
    assert registry.supports_retry("validate_request") is original
    first.assert_not_called()
    second.assert_not_called()
