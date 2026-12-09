from http import HTTPStatus

from backend_core.database import check_database
from flask import Blueprint, current_app
from sqlalchemy.exc import SQLAlchemyError

from src.schemas import HealthSchema

blp = Blueprint("health", __name__)


@blp.get("/health")
def get_health() -> dict[str, str]:
    response = HealthSchema(status="ok", service="API Service")
    return response.model_dump(mode="json")


@blp.get("/ready")
def get_readiness() -> tuple[dict[str, str], int]:
    engine = current_app.extensions.get("database_engine")
    status, status_code = "unavailable", HTTPStatus.SERVICE_UNAVAILABLE
    if engine is not None:
        try:
            check_database(engine)
        except SQLAlchemyError:
            current_app.logger.warning("Database readiness check failed.")
        else:
            status, status_code = "ok", HTTPStatus.OK

    response = HealthSchema(status=status, service="API Service")
    return response.model_dump(mode="json"), status_code
