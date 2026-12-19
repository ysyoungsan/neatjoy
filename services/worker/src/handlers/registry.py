
from collections.abc import Callable
from typing import Any

from pydantic import TypeAdapter

from backend_core.schemas.workflow import Key, StepResult


StepHandler = Callable[
    [dict[str, Any]],
    StepResult,
]


class HandlerRegistry:
    """Maintains registered Workflow Step handlers."""

    def __init__(self):
        self._handlers: dict[str, StepHandler] = {}

    def register(
        self,
        key: str,
        handler: StepHandler,
    ) -> None:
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

        self._handlers[key] = handler

    def resolve(self, key: str) -> StepHandler:
        if key not in self._handlers:
            raise KeyError(
                f"Unknown handler: {key}"
            )

        return self._handlers[key]
