"""Business handlers enabled for this Worker deployment."""

from typing import NotRequired, TypedDict

from backend_core.schemas.reconciliation import RECONCILIATION_STEP
from handlers.registry import EvidenceVerifier, HandlerRegistry, ReconciliationHandler, StepHandler


class HandlerRegistration(TypedDict):
    key: str
    handler: StepHandler
    retry_safe: NotRequired[bool]
    reconciliation_handler: NotRequired[ReconciliationHandler]
    verify_evidence: NotRequired[EvidenceVerifier]


# Add one entry per implemented Workflow handler key. Keep incompatible versions under distinct keys.
HANDLERS: tuple[HandlerRegistration, ...] = ()


def build_handler_registry() -> HandlerRegistry:
    """Build a fresh registry at startup without invoking any handler."""
    registry = HandlerRegistry()
    for entry in HANDLERS:
        if entry["key"] == RECONCILIATION_STEP:
            raise ValueError("reconcile_step is reserved for internal investigations")
        if (entry.get("reconciliation_handler") is None) != (entry.get("verify_evidence") is None):
            raise ValueError(f"Register the reconciliation handler and evidence verifier together for {entry['key']}")
        registry.register(**entry)
    return registry
