"""HTTP middleware: request ids, mutation protection, security headers.

Mutation protection rationale (local-first deployment):

* the API never listens on the LAN by default (compose binds ``127.0.0.1``),
  but a browser page from another origin must still not be able to drive
  trading endpoints, so state-changing requests are rejected when they carry a
  cross-site ``Origin``;
* every response carries a ``request_id`` that also appears in error bodies,
  so a UI error can be correlated with a job log line.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}
_REJECTED_METHODS = {"TRACE", "TRACK"}

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
}


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Attach ``request.state.request_id`` and echo it back."""

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        for header, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(header, value)
        return response


class MutationGuardMiddleware(BaseHTTPMiddleware):
    """Reject cross-site state changes.

    The product runs as a single-user local service with no authentication:
    the API is bound to ``127.0.0.1`` and the client is the bundled SPA. The
    cross-site ``Origin`` check is kept because it protects state-changing
    endpoints from a random page in the same browser; it is not a login.
    """

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method in _REJECTED_METHODS:
            return _error(request, 405, "method_not_allowed", "TRACE is not allowed")

        is_mutation = request.method not in _SAFE_METHODS
        origin = request.headers.get("origin")

        if is_mutation and origin:
            allowed = _origin_allowed(origin, request)
            if not allowed:
                return _error(
                    request,
                    403,
                    "cross_site_blocked",
                    "cross-site state-changing request blocked",
                )

        return await call_next(request)


def _origin_allowed(origin: str, request: Request) -> bool:
    """Same-origin (or configured dev host) only."""
    host = request.headers.get("host", "")
    if not origin or origin == "null":
        return False
    without_scheme = origin.split("://", 1)[-1]
    if without_scheme == host:
        return True
    # Vite dev server proxies /api, so the Origin it forwards is its own host;
    # allow the standard localhost dev ports explicitly.
    dev_hosts = {"localhost:5173", "127.0.0.1:5173", "localhost:8000", "127.0.0.1:8000"}
    return without_scheme in dev_hosts and host.split(":")[0] in {"localhost", "127.0.0.1", "api"}


def _error(request: Request, status: int, code: str, message: str) -> JSONResponse:
    request_id = getattr(request.state, "request_id", "")
    return JSONResponse(
        status_code=status,
        content={
            "error": {
                "code": code,
                "message": message,
                "field_errors": [],
                "retryable": False,
                "request_id": request_id,
            }
        },
    )
