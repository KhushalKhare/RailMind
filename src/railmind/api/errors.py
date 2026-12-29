"""Structured error envelope, exception handlers and the request-context middleware.

Every non-2xx response is {"error": {"code", "message", "request_id", "details"}}. Validation details
carry location, message and type only (never the submitted values); 500s never carry exception text.
"""
from __future__ import annotations

import logging
import re
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger("railmind.api")
REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_HTTP_CODES = {401: "UNAUTHORIZED", 404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED", 413: "PAYLOAD_TOO_LARGE",
               422: "VALIDATION_ERROR", 503: "NOT_READY"}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: list | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


def request_id_of(request: Request) -> str:
    return getattr(request.state, "request_id", None) or new_request_id()


def new_request_id() -> str:
    return "rq_" + uuid.uuid4().hex[:16]


def envelope(status: int, code: str, message: str, request_id: str, details: list | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "request_id": request_id,
                                   "details": details}}, status_code=status, headers={"X-Request-ID": request_id})


def _validation_details(exc: RequestValidationError) -> list:
    return [{"loc": [str(p) for p in e.get("loc", ())], "msg": str(e.get("msg", ""))[:200],
             "type": str(e.get("type", ""))} for e in exc.errors()]


def install_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError):
        return envelope(exc.status, exc.code, exc.message, request_id_of(request), exc.details)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        return envelope(422, "VALIDATION_ERROR", "request validation failed", request_id_of(request),
                        _validation_details(exc))

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        code = _HTTP_CODES.get(exc.status_code, "HTTP_ERROR")
        msg = {404: "not found", 405: "method not allowed"}.get(exc.status_code, "request failed")
        return envelope(exc.status_code, code, msg, request_id_of(request))

    @app.exception_handler(Exception)
    async def _internal(request: Request, exc: Exception):
        log.error("unhandled %s on %s", type(exc).__name__, request.url.path)
        return envelope(500, "INTERNAL", "internal error", request_id_of(request))


class _TooLarge(Exception):
    pass


class RequestContextMiddleware:
    """Pure ASGI: request id (echo a valid X-Request-ID or generate one), body size limit, and
    security headers on every response."""

    def __init__(self, app, max_body_bytes: int):
        self.app, self.max_body = app, max_body_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        rid = headers.get("x-request-id", "")
        rid = rid if REQUEST_ID.match(rid) else new_request_id()
        scope.setdefault("state", {})["request_id"] = rid
        started = False

        async def send_wrapper(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                hs = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"]
                hs += [(b"x-request-id", rid.encode()), (b"x-content-type-options", b"nosniff"),
                       (b"cache-control", b"no-store")]
                message = {**message, "headers": hs}
            await send(message)

        async def too_large():
            resp = envelope(413, "PAYLOAD_TOO_LARGE", f"request body exceeds {self.max_body} bytes", rid)
            await resp(scope, receive, send_wrapper)

        length = headers.get("content-length")
        if length is not None and length.isdigit() and int(length) > self.max_body:
            return await too_large()
        seen = 0

        async def receive_wrapper():
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self.max_body:
                    raise _TooLarge()
            return message

        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        except _TooLarge:
            if not started:
                await too_large()
