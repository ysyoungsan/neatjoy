
from collections.abc import Callable
from typing import Any

from pydantic import TypeAdapter

from backend_core.schemas.reconciliation import ReconciliationResult
from backend_core.schemas.workflow import Key, StepResult


StepHandler = Callable[
    [dict[str, Any]],
    StepResult,
]


ReconciliationHandler = Callable[
    [dict[str, Any]],
    ReconciliationResult,
]


class HandlerRegistry:
    """Maintains registered handlers and their explicitly declared capabilities.

    Retry safety is a technical property of the registered implementation,
    separate from the pinned Workflow recovery policy. Default to unsafe.
    Reconciliation requires a separate, explicitly registered callable.
    """

    def __init__(self):
        self._handlers: dict[str, tuple[StepHandler, bool, ReconciliationHandler | None]] = {}

    def register(
        self,
        key: str,
        handler: StepHandler,
        *,
        retry_safe: bool = False,
        reconciliation_handler: ReconciliationHandler | None = None,
    ) -> None:
        """Register a callable without executing it.

        Set retry_safe=True only after verifying replay safety for all inputs
        and relevant deployed versions of this handler key, including overlap
        with an expired but still-running execution. Pure handlers or handlers
        with durable, correctly scoped idempotency may qualify. A declaration
        alone neither proves effect safety nor authorises a retry. Register
        a new key for incompatible handler implementations.

        The optional reconciliation handler investigates the original
        operation without replaying it or producing new business effects.
        It must be safe to probe even while an expired execution may still
        be active. Registration declares capability, not evidence that a
        particular operation completed or had no effect. StepExecutor passes
        verified source/probe identifiers and operation_key, not re-resolved
        normal inputs. The probe must use its read-only dependencies to find
        the original operation; verify its evidence independently later.
        """
        TypeAdapter(Key).validate_python(
            key,
            strict=True,
        )

        if key in self._handlers:
            raise ValueError(
                f"Handler already registered: {key}"
            )

        if not callable(handler):
            raise TypeError(
                f"Handler must be callable: {key}"
            )

        if type(retry_safe) is not bool:
            raise TypeError("retry_safe must be a bool")

        if reconciliation_handler is not None:
            if not callable(reconciliation_handler):
                raise TypeError("reconciliation_handler must be callable")
            if reconciliation_handler is handler:
                raise ValueError("Reconciliation handler must be separate from the Step handler")

        self._handlers[key] = (handler, retry_safe, reconciliation_handler)

    def resolve(self, key: str) -> StepHandler:
        if key not in self._handlers:
            raise KeyError(
                f"Unknown handler: {key}"
            )

        return self._handlers[key][0]

    def supports_retry(self, key: str) -> bool:
        """Check declared capability only; unknown handlers are unsafe."""
        registration = self._handlers.get(key)
        return registration is not None and registration[1]

    def supports_reconciliation(self, key: str) -> bool:
        """Check local capability without invoking either handler."""
        registration = self._handlers.get(key)
        return registration is not None and registration[2] is not None

    def resolve_reconciliation(self, key: str) -> ReconciliationHandler:
        """Resolve the separate probe; never fall back to normal execution."""
        registration = self._handlers.get(key)
        if registration is None or registration[2] is None:
            raise KeyError(f"No reconciliation handler registered: {key}")
        return registration[2]
