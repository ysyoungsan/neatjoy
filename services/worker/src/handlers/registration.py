"""Business handlers enabled for this Worker deployment."""

from collections.abc import Callable
from typing import NotRequired, TypedDict

from sqlalchemy.orm import Session

from backend_core.config import DEFAULT_MESSAGING, MessagingConfig
from backend_core.schemas.booking import (
    GENERATE_QUOTE_HANDLER, OWNER_APPROVAL_HANDLER, QUOTE_APPROVAL_HANDLER, VALIDATE_REQUEST_HANDLER,
)
from backend_core.schemas.reconciliation import RECONCILIATION_STEP
from backend_core.services.approval_service import ApprovalService
from backend_core.services.quote_service import QuoteService
from handlers.booking import (
    GenerateQuoteHandler, RequestOwnerApprovalHandler, RequestQuoteApprovalHandler, ValidateRequestHandler,
)
from handlers.registry import EvidenceVerifier, HandlerRegistry, ReconciliationHandler, StepHandler


class HandlerRegistration(TypedDict):
    key: str
    handler: StepHandler
    retry_safe: NotRequired[bool]
    reconciliation_handler: NotRequired[ReconciliationHandler]
    verify_evidence: NotRequired[EvidenceVerifier]


class HandlerRegistryFactory:
    """Bind process-local dependencies once, without opening a Session."""

    def __init__(self, session_factory: Callable[[], Session], *, messaging: MessagingConfig = DEFAULT_MESSAGING):
        self.session_factory = session_factory
        self._messaging = messaging

    def registrations(self) -> tuple[HandlerRegistration, ...]:
        approvals = ApprovalService(self.session_factory, messaging=self._messaging)
        return (
            HandlerRegistration(key=VALIDATE_REQUEST_HANDLER, handler=ValidateRequestHandler(), retry_safe=True),
            HandlerRegistration(key=OWNER_APPROVAL_HANDLER, handler=RequestOwnerApprovalHandler(approvals), retry_safe=True),
            HandlerRegistration(
                key=GENERATE_QUOTE_HANDLER, handler=GenerateQuoteHandler(QuoteService(self.session_factory)), retry_safe=True,
            ),
            HandlerRegistration(key=QUOTE_APPROVAL_HANDLER, handler=RequestQuoteApprovalHandler(approvals), retry_safe=True),
        )

    def build(self) -> HandlerRegistry:
        """Build a fresh registry at startup without invoking any handler."""
        registry = HandlerRegistry()
        for entry in self.registrations():
            if entry["key"] == RECONCILIATION_STEP:
                raise ValueError("reconcile_step is reserved for internal investigations")
            if (entry.get("reconciliation_handler") is None) != (entry.get("verify_evidence") is None):
                raise ValueError(f"Register the reconciliation handler and evidence verifier together for {entry['key']}")
            registry.register(**entry)
        return registry
