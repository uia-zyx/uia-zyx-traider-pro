"""Idempotency support for mutating endpoints.

The spec requires ``Idempotency-Key`` for order submission and experiment
launch. Behaviour implemented here:

* the key is scoped per endpoint + account (``scope``) so the same key reused
  on a different route is not silently accepted;
* the first request stores a fingerprint of the canonical payload;
* a replay with the same fingerprint returns the stored response verbatim;
* a replay with a *different* payload raises 409 (conflict), never a silent
  overwrite;
* an in-flight marker makes concurrent duplicates fail with 409 busy rather
  than executing twice.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .db import Database
from .errors import BusyError, ConflictError, FieldError, ValidationError
from .ids import content_hash
from .timeutil import utc_now_iso

_INFLIGHT = "__inflight__"
_IDEMPOTENCY_TTL_SECONDS = 7 * 24 * 3600


@dataclass(slots=True)
class StoredResponse:
    status_code: int
    body: dict[str, Any]
    replayed: bool = False


def fingerprint(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return content_hash(canonical, length=32)


def require_key(key: str | None, *, what: str) -> str:
    """Validate and normalise an ``Idempotency-Key`` header value.

    Field errors must be :class:`FieldError` instances (not dicts), because the
    global handler serialises them through ``FieldError.to_dict``.
    """
    if key is None or key.strip() == "":
        raise ValidationError(
            f"Idempotency-Key header is required for {what}",
            code="idempotency_key_required",
            field_errors=[
                FieldError(
                    field="Idempotency-Key",
                    message="header is required",
                    code="missing",
                )
            ],
        )
    cleaned = key.strip()
    if len(cleaned) > 200:
        raise ValidationError(
            "Idempotency-Key is too long",
            code="idempotency_key_too_long",
            field_errors=[
                FieldError(
                    field="Idempotency-Key",
                    message="max 200 characters",
                    code="too_long",
                )
            ],
        )
    return cleaned


class IdempotencyStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def _reserve(self, scope: str, key: str, fp: str) -> None:
        now = utc_now_iso()
        try:
            with self.db.transaction() as tx:
                tx.execute(
                    """
                    INSERT INTO idempotency_keys(scope, key, fingerprint, response, status_code, created_at)
                    VALUES(?,?,?,?,?,?)
                    """,
                    (scope, key, fp, json.dumps({"in_flight": True}), 102, now),
                )
        except sqlite3.IntegrityError:
            row = self.db.query_one(
                "SELECT fingerprint, response, status_code FROM idempotency_keys WHERE scope=? AND key=?",
                (scope, key),
            )
            if row is None:  # pragma: no cover - race resolved by retry
                raise BusyError("idempotency reservation lost, retry") from None
            if row["fingerprint"] != fp:
                raise ConflictError(
                    "Idempotency-Key was already used with a different payload",
                    code="idempotency_key_reuse",
                ) from None
            body = json.loads(row["response"])
            if body.get("in_flight"):
                raise BusyError(
                    "A request with this Idempotency-Key is still in flight",
                    code="idempotency_in_flight",
                ) from None
            raise _ReplayedResponse(
                StoredResponse(status_code=int(row["status_code"]), body=body)
            ) from None

    def _complete(self, scope: str, key: str, result: StoredResponse) -> None:
        with self.db.transaction() as tx:
            tx.execute(
                "UPDATE idempotency_keys SET response=?, status_code=? WHERE scope=? AND key=?",
                (json.dumps(result.body), result.status_code, scope, key),
            )

    def _release(self, scope: str, key: str) -> None:
        with self.db.transaction() as tx:
            tx.execute(
                "DELETE FROM idempotency_keys WHERE scope=? AND key=? AND status_code=102",
                (scope, key),
            )

    async def execute(
        self,
        *,
        scope: str,
        key: str,
        payload: Any,
        handler: Callable[[], Awaitable[StoredResponse]],
    ) -> StoredResponse:
        """Run ``handler`` once per key, replaying the stored response after.

        A replay is returned as a normal value (with ``replayed=True``) rather
        than raised, so callers cannot accidentally turn a duplicate into a 500.
        """
        fp = fingerprint(payload)
        try:
            self._reserve(scope, key, fp)
        except _ReplayedResponse as replayed:
            stored = replayed.stored
            return StoredResponse(status_code=stored.status_code, body=stored.body, replayed=True)
        try:
            result = await handler()
        except BaseException:
            self._release(scope, key)
            raise
        self._complete(scope, key, result)
        return result

    def purge_expired(self, *, ttl_seconds: int = _IDEMPOTENCY_TTL_SECONDS) -> int:
        from datetime import UTC, datetime, timedelta

        cutoff = (datetime.now(UTC) - timedelta(seconds=ttl_seconds)).isoformat().replace("+00:00", "Z")
        with self.db.transaction() as tx:
            cursor = tx.execute(
                "DELETE FROM idempotency_keys WHERE created_at < ? AND status_code != 102", (cutoff,)
            )
            return int(cursor.rowcount or 0)


class _ReplayedResponse(Exception):
    """Internal control-flow signal carrying the stored response."""

    def __init__(self, stored: StoredResponse) -> None:
        super().__init__("replayed")
        self.stored = stored


def replay_of(exc: BaseException) -> StoredResponse | None:
    if isinstance(exc, _ReplayedResponse):
        return exc.stored
    return None
