"""Shared query validation for paginated Flask endpoints."""

from http import HTTPStatus

from flask import abort, request
from pydantic import ValidationError

from src.schemas import PageQuery


class ApiRequest:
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
