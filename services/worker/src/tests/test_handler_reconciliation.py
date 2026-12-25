"""Reconciliation is a separately registered, non-executing lookup."""

from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from handlers.registry import HandlerRegistry


@pytest.mark.parametrize("registered", [False, True])
def test_no_reconciliation_capability_never_falls_back_to_normal_handler(registered):
    registry = HandlerRegistry()
    handler = Mock()
    if registered:
        registry.register("handler", handler, retry_safe=True)
    assert registry.supports_reconciliation("handler") is False
    with pytest.raises(KeyError, match="No reconciliation handler registered"):
        registry.resolve_reconciliation("handler")
    handler.assert_not_called()


@pytest.mark.parametrize("retry_safe", [False, True])
def test_reconciliation_registration_is_independent_of_retry_capability(retry_safe):
    registry = HandlerRegistry()
    handler, probe = Mock(), Mock()
    registry.register("handler", handler, retry_safe=retry_safe, reconciliation_handler=probe)
    assert registry.resolve("handler") is handler
    assert registry.resolve_reconciliation("handler") is probe
    assert registry.supports_retry("handler") is retry_safe
    assert registry.supports_reconciliation("handler") is True
    handler.assert_not_called()
    probe.assert_not_called()


def test_reconciliation_capability_is_scoped_to_handler_key():
    registry = HandlerRegistry()
    handler, probe = Mock(), Mock()
    registry.register("first_handler", handler, reconciliation_handler=probe)
    registry.register("other_handler", handler)
    assert registry.supports_reconciliation("first_handler") is True
    assert registry.supports_reconciliation("other_handler") is False
    with pytest.raises(KeyError):
        registry.resolve_reconciliation("other_handler")
    handler.assert_not_called()
    probe.assert_not_called()


@pytest.mark.parametrize("invalid", [False, 0, 1, "probe", [], object()])
def test_reconciliation_registration_rejects_non_callable_without_partial_registration(invalid):
    registry = HandlerRegistry()
    handler = Mock()
    with pytest.raises(TypeError, match="reconciliation_handler must be callable"):
        registry.register("handler", handler, reconciliation_handler=invalid)
    assert registry.supports_reconciliation("handler") is False
    assert registry.supports_retry("handler") is False
    with pytest.raises(KeyError):
        registry.resolve("handler")
    handler.assert_not_called()


def test_normal_handler_cannot_be_registered_as_its_own_probe():
    registry = HandlerRegistry()
    handler = Mock()
    with pytest.raises(ValueError, match="must be separate"):
        registry.register("handler", handler, reconciliation_handler=handler)
    assert registry.supports_reconciliation("handler") is False
    with pytest.raises(KeyError):
        registry.resolve("handler")
    handler.assert_not_called()


@pytest.mark.parametrize("existing_probe", [False, True])
def test_duplicate_registration_cannot_replace_or_add_reconciliation_capability(existing_probe):
    registry = HandlerRegistry()
    handler, probe, replacement = Mock(), Mock(), Mock()
    registry.register("handler", handler, reconciliation_handler=probe if existing_probe else None)
    with pytest.raises(ValueError, match="Handler already registered"):
        registry.register("handler", handler, reconciliation_handler=replacement)
    assert registry.resolve("handler") is handler
    assert registry.supports_reconciliation("handler") is existing_probe
    if existing_probe:
        assert registry.resolve_reconciliation("handler") is probe
    else:
        with pytest.raises(KeyError):
            registry.resolve_reconciliation("handler")
    handler.assert_not_called()
    probe.assert_not_called()
    replacement.assert_not_called()


def test_invalid_normal_registration_does_not_register_a_probe():
    registry = HandlerRegistry()
    probe = Mock()
    with pytest.raises(TypeError, match="Handler must be callable"):
        registry.register("handler", None, reconciliation_handler=probe)
    assert registry.supports_reconciliation("handler") is False
    with pytest.raises(ValidationError):
        registry.register("not a key", Mock(), reconciliation_handler=probe)
    assert registry.supports_reconciliation("not a key") is False
    probe.assert_not_called()
