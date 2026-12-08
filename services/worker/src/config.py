"""Runtime settings for the NeatJoy Worker."""

from os import getenv
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr


class OpenAISettings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    api_key: SecretStr = Field(validation_alias="OPENAI_API_KEY", min_length=1)
    model: str = Field(validation_alias="OPENAI_MODEL", min_length=1)
    timeout_seconds: float = Field(
        validation_alias="OPENAI_TIMEOUT_SECONDS", gt=0, allow_inf_nan=False
    )
    max_retries: int = Field(validation_alias="OPENAI_MAX_RETRIES", ge=0)

    @classmethod
    def from_env(cls) -> Self:
        """Read the process environment when initializing OpenAI inference."""
        values: dict[str, str | SecretStr] = {}
        for name in (
            "OPENAI_API_KEY",
            "OPENAI_MODEL",
            "OPENAI_TIMEOUT_SECONDS",
            "OPENAI_MAX_RETRIES",
        ):
            value = getenv(name)
            if value is not None:
                value = value.strip()
                values[name] = SecretStr(value) if name == "OPENAI_API_KEY" else value

        return cls.model_validate(values)
