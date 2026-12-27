"""Every error leaves the API as {"error": {"code", "message", "details"}}."""
import logging

import asyncpg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException

log = logging.getLogger("tomato")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


def _body(status: int, code: str, message: str, details=None, headers=None) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message, "details": details}}, status, headers=headers
    )


def install(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def api_error(_: Request, e: ApiError):
        return _body(e.status, e.code, e.message, e.details)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, e: RequestValidationError):
        details = [
            {"field": ".".join(str(p) for p in err["loc"]), "message": err["msg"]}
            for err in e.errors()
        ]
        return _body(422, "validation_error", "The request is not valid.", details)

    @app.exception_handler(asyncpg.DataError)
    async def bad_data(_: Request, e: asyncpg.DataError):
        # For example a NUL character, which Postgres cannot store as text.
        return _body(422, "validation_error", "The request contains a value that cannot be stored.")

    @app.exception_handler(RedisError)
    async def redis_down(request: Request, e: RedisError):
        log.error("redis failed on %s %s", request.method, request.url.path, exc_info=e)
        return _body(503, "unavailable", "A service we depend on is down. Try again shortly.")

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, e: HTTPException):
        code = {404: "not_found", 405: "method_not_allowed"}.get(e.status_code, "http_error")
        return _body(e.status_code, code, str(e.detail), headers=e.headers)

    @app.exception_handler(Exception)
    async def crash(request: Request, e: Exception):
        log.error("unhandled error on %s %s", request.method, request.url.path, exc_info=e)
        return _body(500, "internal_error", "Something went wrong.")
