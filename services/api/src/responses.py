"""Shared JSON responses and application-wide Flask error handling."""

from http import HTTPStatus

from flask import Flask, Response, current_app, request
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import HTTPException

from src.clients.supabase_auth_client import SupabaseAuthUnavailable
from src.schemas import ErrorResponse


class ApiResponse:
    @classmethod
    def register(cls, app: Flask) -> None:
        app.after_request(cls._prevent_caching)
        app.register_error_handler(HTTPException, cls._http_error)
        app.register_error_handler(SQLAlchemyError, cls._unavailable)
        app.register_error_handler(SupabaseAuthUnavailable, cls._unavailable)
        app.register_error_handler(Exception, cls._unexpected)

    @staticmethod
    def json(body: BaseModel, status: HTTPStatus = HTTPStatus.OK) -> Response:
        return Response(body.model_dump_json(), status=status, mimetype="application/json")

    @classmethod
    def error(cls, status: HTTPStatus) -> Response:
        return cls.json(ErrorResponse.for_status(status), status)

    @staticmethod
    def _prevent_caching(response: Response) -> Response:
        response.headers["Cache-Control"] = "no-store"
        return response

    @staticmethod
    def _http_error(error: HTTPException) -> Response:
        # Preserve protocol headers such as Allow without exposing exception details.
        response = error.get_response()
        body = ErrorResponse.for_status(HTTPStatus(response.status_code))
        response.set_data(body.model_dump_json())
        response.mimetype = "application/json"
        return response

    @classmethod
    def _unavailable(cls, error: Exception) -> Response:
        current_app.logger.warning("Dependency unavailable at %s (%s).", request.endpoint, type(error).__name__)
        return cls.error(HTTPStatus.SERVICE_UNAVAILABLE)

    @classmethod
    def _unexpected(cls, error: Exception) -> Response:
        current_app.logger.error("Unexpected error at %s (%s).", request.endpoint, type(error).__name__)
        return cls.error(HTTPStatus.INTERNAL_SERVER_ERROR)
