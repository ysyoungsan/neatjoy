"""Prototype schema additions; merge with existing Worker schemas.py."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Key = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
StepType = Literal["function", "agent", "approval", "input_request", "event"]
StepStatus = Literal["idle", "running", "waiting", "completed", "failed", "skipped"]
JobStatus = Literal["idle", "running", "waiting", "completed", "declined", "failed"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class StepInput(Contract):
    key: Key
    source: Literal["ticket", "context", "output", "state", "database", "approval", "input_request"]
    required: bool = True


class StepOutput(Contract):
    key: Key
    type: Literal["value", "reference", "file"]
    entity: Key | None = None
    required: bool = True

    @model_validator(mode="after")
    def check_entity(self):
        if (self.type == "reference") != (self.entity is not None):
            raise ValueError("entity is required for reference outputs only")
        return self


class StepDefinition(Contract):
    key: Key
    name: str | None = None
    type: StepType
    handler: Key
    inputs: list[StepInput] = Field(default_factory=list)
    outputs: list[StepOutput] = Field(default_factory=list)
    next: str | None = None
    transitions: dict[Key, str] | None = None

    @model_validator(mode="after")
    def validate_contract(self):
        if self.next is not None and self.transitions is not None:
            raise ValueError("next and transitions are mutually exclusive")
        if self.transitions is not None and not self.transitions:
            raise ValueError("transitions cannot be empty")
        for group in (self.inputs, self.outputs):
            keys = [item.key for item in group]
            if len(keys) != len(set(keys)):
                raise ValueError("duplicate input or output key in step")
        return self


class WorkflowDefinition(Contract):
    schema_version: Literal[2]
    steps: list[StepDefinition] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_graph(self):
        positions = {step.key: i for i, step in enumerate(self.steps)}
        if len(positions) != len(self.steps):
            raise ValueError("duplicate step key")
        for i, step in enumerate(self.steps):
            destinations = list(step.transitions.values()) if step.transitions is not None else [step.next or "$next"]
            if step.next == "":
                raise ValueError("empty next target")
            for target in destinations:
                if target in ("$next", "$declined"):
                    continue
                if target not in positions:
                    raise ValueError(f"{step.key}: unknown destination {target!r}")
                if positions[target] <= i:
                    raise ValueError(f"{step.key}: destination must point forward")
        # Reject structurally unreachable steps; outcomes themselves are validated at runtime.
        reachable = {0}
        for i, step in enumerate(self.steps):
            if i not in reachable:
                continue
            targets = list(step.transitions.values()) if step.transitions is not None else [step.next or "$next"]
            for target in targets:
                if target == "$next" and i + 1 < len(self.steps):
                    reachable.add(i + 1)
                elif target != "$declined" and target != "$next":
                    reachable.add(positions[target])
        if len(reachable) != len(self.steps):
            raise ValueError("workflow contains unreachable steps")
        return self


class StepResult(Contract):
    """Prototype routing result; production adds validated outputs and error details."""
    status: Literal["completed", "waiting", "failed"]
    outcome: Key | None = None

    @model_validator(mode="after")
    def validate_outcome(self):
        if self.status != "completed" and self.outcome is not None:
            raise ValueError("only a completed step can have a routing outcome")
        return self


class StepProgress(Contract):
    key: Key
    status: StepStatus = "idle"
    outcome: Key | None = None

    @model_validator(mode="after")
    def validate_outcome(self):
        if self.status != "completed" and self.outcome is not None:
            raise ValueError("only a completed step can have a routing outcome")
        return self


class JobProgress(Contract):
    """Routing-only projection of a single Job in State.data.jobs, not a new DB schema."""
    status: JobStatus = "idle"
    steps: list[StepProgress] = Field(min_length=1)


class JobResult(Contract):
    status: Literal["waiting", "completed", "declined", "failed"]
    progress: JobProgress
