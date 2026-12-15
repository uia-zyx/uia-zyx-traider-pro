"""Structured error taxonomy shared by every router.

Wire shape (see spec §"API: общие правила")::

    {"code": "...", "message": "...", "field_errors": [...], "retryable": bool,
     "request_id": "..."}
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException


@dataclass(slots=True)
class FieldError:
    field: str
    message: str
    code: str = "invalid"

    def to_dict(self) -> dict[str, str]:
        return {"field": self.field, "message": self.message, "code": self.code}


def _as_field_error(item: FieldError | dict[str, str]) -> FieldError:
    """Accept both the dataclass and the legacy mapping form."""
    if isinstance(item, FieldError):
        return item
    return FieldError(
        field=str(item.get("field", "")),
        message=str(item.get("message", "")),
        code=str(item.get("code", "invalid")),
    )


class TraiderError(Exception):
    """Base class for every domain error that maps to a structured HTTP response."""

    status_code: int = 500
    code: str = "internal_error"
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        field_errors: list[FieldError | dict[str, str]] | None = None,
        code: str | None = None,
        status_code: int | None = None,
        retryable: bool | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        # Some call sites still pass plain dicts; normalising here keeps the
        # error handler's ``.to_dict()`` contract valid for every caller instead
        # of turning a validation error into an AttributeError (HTTP 500).
        self.field_errors = [_as_field_error(item) for item in (field_errors or [])]
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        if retryable is not None:
            self.retryable = retryable
        self.details = details or {}


class NotFoundError(TraiderError):
    status_code = 404
    code = "not_found"


class ConflictError(TraiderError):
    status_code = 409
    code = "conflict"


class BusyError(TraiderError):
    status_code = 409
    code = "busy"
    retryable = True


class ValidationError(TraiderError):
    status_code = 422
    code = "invalid"


class UnauthorizedError(TraiderError):
    status_code = 401
    code = "unauthorized"


class ForbiddenError(TraiderError):
    status_code = 403
    code = "forbidden"


class ProviderUnavailableError(TraiderError):
    status_code = 503
    code = "provider_unavailable"
    retryable = True


class NotImplementedFeatureError(TraiderError):
    """Used instead of returning a fake success for an unimplemented capability."""

    status_code = 501
    code = "not_implemented"


@dataclass(slots=True)
class ErrorBody:
    code: str
    message: str
    field_errors: list[dict[str, str]] = field(default_factory=list)
    retryable: bool = False
    request_id: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "field_errors": self.field_errors,
            "retryable": self.retryable,
            "request_id": self.request_id,
        }
        if self.details:
            payload["details"] = self.details
        return payload


def install_error_handlers(app: FastAPI) -> None:
    """Register handlers so every failure uses the same envelope."""

    def _request_id(request: Request) -> str:
        return getattr(request.state, "request_id", "")

    @app.exception_handler(TraiderError)
    async def _traider_handler(request: Request, exc: TraiderError) -> JSONResponse:
        body = ErrorBody(
            code=exc.code,
            message=exc.message,
            field_errors=[fe.to_dict() for fe in exc.field_errors],
            retryable=exc.retryable,
            request_id=_request_id(request),
            details=exc.details,
        )
        return JSONResponse(status_code=exc.status_code, content={"error": body.to_dict()})

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            FieldError(
                field=".".join(str(part) for part in err.get("loc", ())[1:]) or "body",
                message=str(err.get("msg", "invalid value")),
                code=str(err.get("type", "invalid")),
            )
            for err in exc.errors()
        ]
        body = ErrorBody(
            code="invalid",
            message="Request validation failed",
            field_errors=[fe.to_dict() for fe in errors],
            request_id=_request_id(request),
        )
        return JSONResponse(status_code=422, content={"error": body.to_dict()})

    @app.exception_handler(StarletteHTTPException)
    async def _http_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        body = ErrorBody(
            code=_CODE_BY_STATUS.get(exc.status_code, "http_error"),
            message=str(exc.detail),
            retryable=exc.status_code in {429, 503},
            request_id=_request_id(request),
        )
        return JSONResponse(status_code=exc.status_code, content={"error": body.to_dict()})

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:  # noqa: ARG001
        body = ErrorBody(
            code="internal_error",
            message="Internal server error",
            retryable=False,
            request_id=_request_id(request),
        )
        return JSONResponse(status_code=500, content={"error": body.to_dict()})


_CODE_BY_STATUS: dict[int, str] = {
    400: "invalid",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "too_large",
    422: "invalid",
    429: "rate_limited",
    501: "not_implemented",
    503: "provider_unavailable",
}
