from flask import Blueprint

from src.schemas import HealthSchema

blp = Blueprint("health", __name__)


@blp.get("/health")
def get_health() -> dict[str, str]:
    response = HealthSchema(status="ok", service="API Service")
    return response.model_dump(mode="json")
