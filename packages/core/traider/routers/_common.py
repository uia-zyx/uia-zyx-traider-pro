"""Shared router helpers: pagination, idempotency, cursor handling."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Query, Request
from fastapi.responses import JSONResponse

from ..db import get_databases
from ..idempotency import IdempotencyStore, StoredResponse, replay_of, require_key


def request_id_of(request: Request) -> str:
    return getattr(request.state, "request_id", "")


def idempotency_store() -> IdempotencyStore:
    return IdempotencyStore(get_databases().jobs)


async def run_idempotent(
    *,
    scope: str,
    key: str | None,
    payload: Any,
    handler: Callable[[], Awaitable[tuple[int, dict[str, Any]]]],
    what: str,
) -> JSONResponse:
    """Execute ``handler`` exactly once per ``(scope, key, payload)``."""
    cleaned = require_key(key, what=what)
    store = idempotency_store()

    async def _wrapped() -> StoredResponse:
        status, body = await handler()
        return StoredResponse(status_code=status, body=body)

    stored = await store.execute(scope=scope, key=cleaned, payload=payload, handler=_wrapped)
    headers = {"Idempotent-Replayed": "true"} if stored.replayed else None
    return JSONResponse(status_code=stored.status_code, content=stored.body, headers=headers)


def page_links(base_path: str, cursor: str | None, next_cursor: str | None) -> dict[str, str | None]:
    return {"self": f"{base_path}?cursor={cursor or ''}", "next": next_cursor}


def parse_json_field(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


LimitQuery = Query(default=50, ge=1, le=200, description="Размер страницы")
CursorQuery = Query(default=None, description="Курсор следующей страницы")

__all__ = [
    "CursorQuery",
    "LimitQuery",
    "idempotency_store",
    "page_links",
    "parse_json_field",
    "request_id_of",
    "run_idempotent",
]
