from pydantic import BaseModel, ConfigDict


class HealthSchema(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: str
    service: str
