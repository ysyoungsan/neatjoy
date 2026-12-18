
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)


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
    key: Key
    source: InputSource
    required: bool = True


# Step output definition

class StepOutput(Contract):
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
    key: Key
    name: str | None = None
    type: StepType
    handler: Key

    inputs: list[StepInput] = Field(
        default_factory=list
    )

    outputs: list[StepOutput] = Field(
        default_factory=list
    )

    next: str | None = None
    transitions: dict[Key, str] | None = None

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


# Workflow definition

class WorkflowDefinition(Contract):
    schema_version: Literal[2]

    steps: list[StepDefinition] = Field(
        min_length=1
    )

    @model_validator(mode="after")
    def validate_graph(self):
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

            destinations = (
                list(step.transitions.values())
                if step.transitions is not None
                else [step.next or "$next"]
            )

            for target in destinations:

                if target in ("$next", "$declined"):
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

            destinations = (
                list(step.transitions.values())
                if step.transitions is not None
                else [step.next or "$next"]
            )

            for target in destinations:

                if target == "$next":
                    if i + 1 < len(self.steps):
                        reachable.add(i + 1)

                elif target != "$declined":
                    reachable.add(positions[target])

        if len(reachable) != len(self.steps):
            raise ValueError(
                "Workflow contains unreachable steps"
            )

        return self
