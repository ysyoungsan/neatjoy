"""Editable configuration files use logical keys. Published Job plans use pinned IDs."""

from typing import Annotated

from pydantic import AfterValidator, Field

from backend_core.config import BookingConfig

from .rules import DisplayText
from .workflow import Contract, WorkflowDefinition


ConfigKey = Annotated[str, AfterValidator(BookingConfig.validate_key)]
ConfigName = Annotated[DisplayText, Field(max_length=150)]


class WorkflowConfig(Contract):
    key: ConfigKey
    name: ConfigName
    definition: WorkflowDefinition


class JobConfig(Contract):
    name: ConfigName
    workflow_key: ConfigKey


class JobPlanConfig(Contract):
    jobs: list[JobConfig] = Field(min_length=1)


class TicketTypeConfig(Contract):
    key: ConfigKey
    name: ConfigName
    job_plan: JobPlanConfig
