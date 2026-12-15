"""Strict Pydantic v2 DTO base classes.

Every request/response model inherits from :class:`ApiModel`, which enforces
``extra="forbid"`` (so a typo in a client payload is an error, not silence),
rejects NaN/inf, and keeps decimal handling exact.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
)

from .timeutil import from_iso, to_iso


def _reject_blank(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped == "":
            raise ValueError("must not be blank")
        return stripped
    return value


def _coerce_utc(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return from_iso(value)
        except ValueError as exc:
            raise ValueError(
                "expected UTC ISO-8601 timestamp with offset (e.g. 2024-05-01T10:00:00Z)"
            ) from exc
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("timestamp must be timezone-aware UTC")
        return value
    return value


def _coerce_decimal(value: Any) -> Any:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("decimal must be finite")
        return value
    if isinstance(value, bool):
        raise ValueError("boolean is not a decimal")
    if isinstance(value, (int, str)):
        try:
            parsed = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError("invalid decimal string") from exc
        if not parsed.is_finite():
            raise ValueError("decimal must be finite")
        return parsed
    if isinstance(value, float):
        # Floats are accepted only so that JSON round-trips of already-computed
        # metrics do not explode; exact money must arrive as strings.
        raise ValueError("use an exact decimal string, not a float")
    return value


UtcDatetime = Annotated[
    datetime,
    BeforeValidator(_coerce_utc),
    PlainSerializer(to_iso, return_type=str, when_used="json"),
]

Money = Annotated[
    Decimal,
    BeforeValidator(_coerce_decimal),
    PlainSerializer(lambda v: format(v, "f"), return_type=str, when_used="json"),
]

NonEmptyStr = Annotated[
    str,
    BeforeValidator(_reject_blank),
    StringConstraints(strip_whitespace=True, min_length=1),
]


class ApiModel(BaseModel):
    """Strict API DTO."""

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        validate_assignment=False,
        ser_json_inf_nan="null",
        str_strip_whitespace=True,
        use_enum_values=True,
        arbitrary_types_allowed=False,
    )


class StrictRequest(ApiModel):
    """Marker base for inbound payloads."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True, str_strip_whitespace=True)


class Page(ApiModel):
    """Cursor pagination envelope used by every list endpoint."""

    next_cursor: str | None = Field(default=None, description="Opaque cursor for the next page")
    limit: int = Field(default=50, ge=1, le=200)
    total: int | None = Field(default=None, description="Known total when cheap to compute")


def paginate_params(limit: int = 50, cursor: str | None = None) -> tuple[int, int]:
    """Decode ``(limit, offset)`` from a plain integer cursor.

    Cursors are opaque to the client but deliberately simple server-side
    (numeric offset) so that ordering stays stable without leaking ids.
    """
    if limit < 1 or limit > 200:
        raise ValueError("limit must be between 1 and 200")
    offset = 0
    if cursor:
        try:
            offset = int(cursor)
        except ValueError as exc:
            raise ValueError("invalid cursor") from exc
        if offset < 0:
            raise ValueError("invalid cursor")
    return offset, limit


def next_cursor(offset: int, limit: int, returned: int) -> str | None:
    if returned < limit:
        return None
    return str(offset + limit)
