"""One error format for every failure:

    {"error": {"code": "file_too_large", "message": "...", "details": [...]}}
"""

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger("watchdog.errors")


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, details: list[Any] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or []


def _body(code: str, message: str, details: list[Any] | None = None) -> dict:
    return {"error": {"code": code, "message": message, "details": details or []}}


def _clean_msg(msg: str) -> str:
    # Pydantic prefixes custom validator errors with "Value error, "; drop it for readability.
    return msg.removeprefix("Value error, ")


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError):
        return JSONResponse(status_code=exc.status_code, content=_body(exc.code, exc.message, exc.details))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError):
        details = [
            {"field": ".".join(str(p) for p in err.get("loc", ())), "message": _clean_msg(err.get("msg", ""))}
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content=_body("validation_error", f"Request failed validation ({len(details)} problem(s))", details),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException):
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return JSONResponse(status_code=exc.status_code, content=_body(code, str(exc.detail)))

    @app.exception_handler(OperationalError)
    async def _db_error(request: Request, exc: OperationalError):
        from app.database import is_missing_schema, repair_schema

        if is_missing_schema(exc):
            repair_schema()
            return JSONResponse(
                status_code=503,
                content=_body(
                    "database_reset",
                    "The database file was deleted or replaced while the server was running. "
                    "The tables have been recreated (empty); retry the request.",
                ),
            )
        log.exception("Database error on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=503, content=_body("database_error", f"Database error: {exc.orig}"))

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception):
        log.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content=_body("internal_error", "Unexpected server error; the server log has the details."),
        )
