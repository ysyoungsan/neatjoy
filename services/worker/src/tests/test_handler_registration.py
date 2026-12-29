"""The central handler list is validated without running business operations."""

from unittest.mock import Mock

import pytest

from handlers import registration


def test_builds_independent_registries_with_explicit_capabilities(monkeypatch):
    validate, request, probe, verify = Mock(), Mock(), Mock(), Mock()
    sessions = Mock()
    monkeypatch.setattr(registration, "handler_registrations", lambda factory: (
        dict(key="validate_request", handler=validate, retry_safe=True),
        dict(key="request_payment", handler=request, reconciliation_handler=probe, verify_evidence=verify),
    ))
    first = registration.build_handler_registry(sessions)
    first.register("local_override", Mock())
    second = registration.build_handler_registry(sessions)
    assert not second.is_registered("local_override")
    assert second.resolve("validate_request") is validate
    assert second.supports_retry("validate_request")
    assert not second.supports_investigation("validate_request")
    assert second.resolve("request_payment") is request
    assert not second.supports_retry("request_payment")
    assert second.resolve_reconciliation("request_payment") is probe
    assert second.supports_investigation("request_payment")
    for operation in (sessions, validate, request, probe, verify):
        operation.assert_not_called()


@pytest.mark.parametrize("missing", ["reconciliation_handler", "verify_evidence"])
def test_rejects_incomplete_investigation_registration(monkeypatch, missing):
    entry = dict(key="request_payment", handler=Mock(), reconciliation_handler=Mock(), verify_evidence=Mock())
    del entry[missing]
    monkeypatch.setattr(registration, "handler_registrations", lambda factory: (entry,))
    with pytest.raises(ValueError, match="together"):
        registration.build_handler_registry(Mock())


@pytest.mark.parametrize("keys,reason", [
    (["reconcile_step"], "reserved"),
    (["validate_request", "validate_request"], "already registered"),
])
def test_rejects_reserved_and_duplicate_handler_keys(monkeypatch, keys, reason):
    entries = tuple(dict(key=key, handler=Mock()) for key in keys)
    monkeypatch.setattr(registration, "handler_registrations", lambda factory: entries)
    with pytest.raises(ValueError, match=reason):
        registration.build_handler_registry(Mock())
