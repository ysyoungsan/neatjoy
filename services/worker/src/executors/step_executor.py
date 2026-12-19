
from backend_core.schemas.workflow import (
    StepDefinition,
    StepResult,
)

from schemas import StepExecutionContext


class StepExecutor:
    """Executes an individual Workflow Step."""

    def execute(
        self,
        step: StepDefinition,
        context: StepExecutionContext,
    ) -> StepResult:
        raise NotImplementedError(
            "Step execution is not implemented yet"
        )
