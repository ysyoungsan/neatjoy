"""Shared query validation for paginated Flask endpoints."""

from http import HTTPStatus

from flask import abort, current_app, request
from pydantic import ValidationError

from src.schemas import PageQuery, TicketFilterQuery


class ApiRequest:
    @staticmethod
    def require_no_body() -> None:
        request.max_content_length = current_app.config["APPROVAL_MAX_REQUEST_BYTES"]
        if request.get_data():
            abort(HTTPStatus.BAD_REQUEST)

    @staticmethod
    def ticket_page() -> dict:
        ApiRequest.require_no_body()
        return ApiRequest.page(TicketFilterQuery)

    @staticmethod
    def page(query: type[PageQuery]) -> dict:
        for name, values in request.args.lists():
            field = query.model_fields.get(name)
            if field is None or len(values) != 1:
                abort(HTTPStatus.BAD_REQUEST)
            if field.annotation is int and not (values[0].isascii() and values[0].isdecimal()):
                abort(HTTPStatus.BAD_REQUEST)
        try:
            return query.model_validate(request.args).model_dump()
        except ValidationError:
            abort(HTTPStatus.BAD_REQUEST)
