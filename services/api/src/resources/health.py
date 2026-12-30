from http import HTTPStatus

from backend_core.database import Database
from flask import Blueprint, Response, abort, current_app

from src.responses import ApiResponse
from src.schemas import HealthSchema

blp = Blueprint("health", __name__)


class HealthResource:
    """Expose process liveness and database readiness separately."""

    @staticmethod
    @blp.get("/health")
    def get_health() -> Response:
        return ApiResponse.json(HealthSchema(status="ok", service=current_app.config["API_TITLE"]))

    @staticmethod
    @blp.get("/ready")
    def get_readiness() -> Response:
        engine = current_app.extensions.get("database_engine")
        if engine is None:
            abort(HTTPStatus.SERVICE_UNAVAILABLE)
        Database(engine).check()
        return HealthResource.get_health()
