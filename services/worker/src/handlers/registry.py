
from collections.abc import Callable
from typing import Any

from pydantic import TypeAdapter

from backend_core.schemas.workflow import Key, StepResult


StepHandler = Callable[
    [dict[str, Any]],
    StepResult,
]


class HandlerRegistry:
    """Maintains registered handlers and their explicitly declared capabilities.

    Retry safety is a technical property of the registered implementation,
    separate from the pinned Workflow recovery policy. Default to unsafe.
    """

    def __init__(self):
        self._handlers: dict[str, tuple[StepHandler, bool]] = {}

    def register(
        self,
        key: str,
        handler: StepHandler,
        *,
        retry_safe: bool = False,
    ) -> None:
        """Register a callable without executing it.

        Set retry_safe=True only after verifying replay safety for all inputs
        and relevant deployed versions of this handler key, including overlap
        with an expired but still-running execution. Pure handlers or handlers
        with durable, correctly scoped idempotency may qualify. A declaration
        alone neither proves effect safety nor authorises a retry. Register
        a new key for incompatible handler implementations.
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

        self._handlers[key] = (handler, retry_safe)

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
