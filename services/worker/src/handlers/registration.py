"""Business handlers enabled for this Worker deployment."""

from collections.abc import Callable
from functools import partial
from typing import NotRequired, TypedDict

from sqlalchemy.orm import Session

from backend_core.schemas.booking import OWNER_APPROVAL_HANDLER, QUOTE_APPROVAL_HANDLER
from backend_core.schemas.reconciliation import RECONCILIATION_STEP
from backend_core.services.approval_service import ApprovalService
from backend_core.services.quote_service import QuoteService
from handlers.booking import generate_quote, request_owner_approval, request_quote_approval, validate_request
from handlers.registry import EvidenceVerifier, HandlerRegistry, ReconciliationHandler, StepHandler


class HandlerRegistration(TypedDict):
    key: str
    handler: StepHandler
    retry_safe: NotRequired[bool]
    reconciliation_handler: NotRequired[ReconciliationHandler]
    verify_evidence: NotRequired[EvidenceVerifier]


def handler_registrations(session_factory: Callable[[], Session]) -> tuple[HandlerRegistration, ...]:
    """Bind each operation's services here once per Worker, without opening a Session."""
    approvals = ApprovalService(session_factory)
    return (
        HandlerRegistration(key="validate_request", handler=validate_request, retry_safe=True),
        HandlerRegistration(
            key=OWNER_APPROVAL_HANDLER, handler=partial(request_owner_approval, approvals=approvals),
            retry_safe=True,
        ),
        HandlerRegistration(
            key="generate_quote", handler=partial(generate_quote, quotes=QuoteService(session_factory)),
            retry_safe=True,
        ),
        HandlerRegistration(
            key=QUOTE_APPROVAL_HANDLER,
            handler=partial(request_quote_approval, approvals=approvals),
            retry_safe=True,
        ),
    )


def build_handler_registry(session_factory: Callable[[], Session]) -> HandlerRegistry:
    """Build a fresh registry at startup without invoking any handler."""
    registry = HandlerRegistry()
    for entry in handler_registrations(session_factory):
        if entry["key"] == RECONCILIATION_STEP:
            raise ValueError("reconcile_step is reserved for internal investigations")
        if (entry.get("reconciliation_handler") is None) != (entry.get("verify_evidence") is None):
            raise ValueError(f"Register the reconciliation handler and evidence verifier together for {entry['key']}")
        registry.register(**entry)
    return registry
