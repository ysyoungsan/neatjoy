
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)


from .recovery import RecoveryConfig
from .statuses import StepResultStatus


# Common types

Key = Annotated[
    str,
    StringConstraints(
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$"
    ),
]

StepType = Literal[
    "function",
    "agent",
    "approval",
    "input_request",
    "event",
]

InputSource = Literal[
    "ticket",
    "context",
    "output",
    "state",
    "database",
    "approval",
    "input_request",
]

OutputType = Literal[
    "value",
    "reference",
    "file",
]


class Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
    )


# Step input definition

class StepInput(Contract):
    """Declares an input required by a Step."""

    key: Key
    source: InputSource
    required: bool = True


# Step output definition

class StepOutput(Contract):
    """Declares an expected output, not an actual execution result."""

    key: Key
    type: OutputType
    entity: Key | None = None
    required: bool = True

    @model_validator(mode="after")
    def validate_entity(self):
        if (self.type == "reference") != (
            self.entity is not None
        ):
            raise ValueError(
                "entity is required for reference outputs only"
            )

        return self


# Step definition

class StepDefinition(Contract):
    """Defines Step execution requirements and routing rules."""

    key: Key
    name: str | None = None
    type: StepType
    handler: Key

    inputs: list[StepInput] = Field(
        default_factory=list,
        description="Expected inputs for Step execution",
    )

    outputs: list[StepOutput] = Field(
        default_factory=list,
        description="Expected outputs from Step execution",
    )

    next: str | None = Field(
        default=None,
        description="Unconditional transition destination",
    )

    transitions: dict[Key, str] | None = Field(
        default=None,
        description="Mapping of business outcomes to destinations",
    )

    recovery: RecoveryConfig | None = Field(
        default=None,
        description="Pinned recovery configuration (schema v3 only)",
    )

    @model_validator(mode="after")
    def validate_contract(self):
        if self.next is not None and self.transitions is not None:
            raise ValueError(
                "next and transitions are mutually exclusive"
            )

        if self.transitions is not None and not self.transitions:
            raise ValueError(
                "transitions cannot be empty"
            )

        for group in (self.inputs, self.outputs):
            keys = [item.key for item in group]

            if len(keys) != len(set(keys)):
                raise ValueError(
                    "Duplicate input or output key"
                )

        return self

    def get_recovery_config(self) -> RecoveryConfig:
        """Return effective policy without altering the pinned definition.

        Legacy Steps and v3 Steps without configuration default to manual.
        A returned policy is not an execution authorisation.
        """
        if self.recovery is None:
            return RecoveryConfig()

        return RecoveryConfig.model_validate(self.recovery)

    def get_destinations(self) -> list[str]:
        """Return all possible transition destinations."""

        if self.transitions is not None:
            return list(self.transitions.values())

        if self.next is not None:
            return [self.next]

        return ["$next"]


# Workflow definition


class WorkflowDefinition(Contract):
    """Defines a versioned, declarative business Workflow."""

    schema_version: Literal[2, 3]

    steps: list[StepDefinition] = Field(
        min_length=1
    )

    @model_validator(mode="after")
    def validate_graph(self):
        # v2 retains its original routing semantics and cannot opt into
        # automatic recovery. Accept null only for default model dumps.
        if self.schema_version == 2 and any(
            step.recovery is not None for step in self.steps
        ):
            raise ValueError(
                "Recovery configuration requires Workflow schema version 3"
            )

        positions = {
            step.key: i
            for i, step in enumerate(self.steps)
        }

        if len(positions) != len(self.steps):
            raise ValueError("Duplicate step key")

        # Validate transition destinations
        for i, step in enumerate(self.steps):

            if step.next == "":
                raise ValueError("Empty next target")

            for target in step.get_destinations():

                if target in ("$next", "$declined", "$completed"):
                    continue

                if target not in positions:
                    raise ValueError(
                        f"{step.key}: unknown destination {target}"
                    )

                if positions[target] <= i:
                    raise ValueError(
                        f"{step.key}: destination must point forward"
                    )

        # Validate reachability
        reachable = {0}

        for i, step in enumerate(self.steps):

            if i not in reachable:
                continue

            for target in step.get_destinations():

                if target == "$next":
                    if i + 1 < len(self.steps):
                        reachable.add(i + 1)

                elif target not in ("$declined", "$completed"):
                    reachable.add(positions[target])

        if len(reachable) != len(self.steps):
            raise ValueError(
                "Workflow contains unreachable steps"
            )

        return self

    def resolve_transition(self, step_key: str, outcome: str | None = None) -> str:
        """Use the same pinned transition for routing and replaying saved progress."""
        for index, step in enumerate(self.steps):
            if step.key == step_key:
                break
        else:
            raise ValueError(f"Unknown step: {step_key}")

        if step.transitions is not None:
            if outcome is None or outcome not in step.transitions:
                raise ValueError(f"{step_key}: missing or unknown outcome {outcome!r}")
            target = step.transitions[outcome]
        else:
            if outcome is not None:
                raise ValueError(f"{step_key}: unexpected outcome {outcome!r}")
            target = step.next or "$next"

        if target != "$next":
            return target
        if index + 1 < len(self.steps):
            return self.steps[index + 1].key
        return "$completed"


class StepResult(Contract):
    """Represents the actual result of a Step execution."""

    status: StepResultStatus

    outcome: Key | None = None

    outputs: dict[Key, Any] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def validate_outcome(self):
        if self.status != "completed" and self.outcome is not None:
            raise ValueError(
                "Outcome is only allowed for completed steps"
            )

        return self
