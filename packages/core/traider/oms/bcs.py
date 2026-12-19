"""BCS broker connections — gated, honest, and deliberately inert.

The spec is unambiguous: no invented BCS endpoints, no invented credentials, no
fake connection status. A connection record therefore starts as
``status='unconfigured'`` with an empty ``endpoint`` and empty
``credentials_ref``.

Rules enforced here:

* a client-supplied endpoint must be ``https://`` and is stored **only** as an
  operator note; ``live_confirmed`` stays ``0`` and ``status`` stays
  ``unconfigured``;
* credentials are never accepted over the API — only a server-side reference
  string (a path/key name), never a secret;
* any attempt to actually connect or trade raises
  ``503 provider_unavailable`` with a Russian explanation.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

from ..db import get_databases
from ..errors import FieldError, NotFoundError, ProviderUnavailableError, ValidationError
from ..ids import connection_id as new_connection_id
from ..timeutil import utc_now_iso

CONNECTION_STATUSES: Final[tuple[str, ...]] = ("unconfigured", "disabled")

PROVIDER_UNAVAILABLE_MESSAGE: Final[str] = (
    "Документация БКС опубликована, но торговое подключение и сверка исполнения не проверены. "
    "Для чтения портфеля в AI-совете задайте серверный BCS_REFRESH_TOKEN. Реальная торговля закрыта."
)

CREDENTIALS_MESSAGE: Final[str] = (
    "Секреты не принимаются через API: укажите только серверную ссылку на хранилище "
    "ключей (например, имя переменной окружения или записи в хранилище)."
)

SECRET_MARKERS: Final[tuple[str, ...]] = (
    "password",
    "passwd",
    "secret=",
    "token=",
    "apikey=",
    "api_key=",
    "bearer ",
)


@dataclass(slots=True)
class ConnectionView:
    connection_id: str
    label: str
    status: str
    endpoint: str
    credentials_ref: str
    live_confirmed: bool
    capabilities: dict[str, Any]
    created_at: str
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "connection_id": self.connection_id,
            "label": self.label,
            "status": self.status,
            "endpoint": self.endpoint,
            "credentials_ref": self.credentials_ref,
            "live_confirmed": self.live_confirmed,
            "capabilities": self.capabilities,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "live_available": False,
            "provider": "BCS",
            "reason": PROVIDER_UNAVAILABLE_MESSAGE,
        }


def _json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _view(row: sqlite3.Row) -> ConnectionView:
    return ConnectionView(
        connection_id=str(row["connection_id"]),
        label=str(row["label"]),
        status=str(row["status"]),
        endpoint=str(row["endpoint"]),
        credentials_ref=str(row["credentials_ref"]),
        live_confirmed=bool(row["live_confirmed"]),
        capabilities=_json_dict(row["capabilities"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _validate_endpoint(endpoint: str) -> str:
    """Accept only a syntactically valid HTTPS URL; never a bare host."""
    cleaned = endpoint.strip()
    if not cleaned:
        return ""
    parts = urlsplit(cleaned)
    if parts.scheme.lower() != "https":
        raise ValidationError(
            "адрес брокера должен начинаться с https:// — иначе подключение небезопасно",
            code="invalid_endpoint_scheme",
            field_errors=[
                FieldError(
                    field="endpoint",
                    message="требуется схема https://",
                    code="invalid_scheme",
                )
            ],
        )
    if not parts.netloc:
        raise ValidationError(
            "адрес брокера не содержит хоста",
            code="invalid_endpoint_host",
        )
    if parts.username or parts.password:
        raise ValidationError(
            "адрес не должен содержать учётные данные: секреты передаются отдельно",
            code="endpoint_contains_credentials",
        )
    if len(cleaned) > 500:
        raise ValidationError("адрес слишком длинный", code="endpoint_too_long")
    return cleaned


def _validate_credentials_ref(credentials_ref: str) -> str:
    cleaned = credentials_ref.strip()
    if not cleaned:
        return ""
    if len(cleaned) > 200:
        raise ValidationError("ссылка на ключи слишком длинная", code="credentials_ref_too_long")
    lowered = cleaned.lower()
    if any(marker in lowered for marker in SECRET_MARKERS):
        raise ValidationError(CREDENTIALS_MESSAGE, code="credentials_not_accepted")
    return cleaned


def create_connection(
    *,
    label: str,
    endpoint: str = "",
    credentials_ref: str = "",
    note: str = "",
    actor: str = "manual",
) -> ConnectionView:
    """Create a *placeholder* connection record. Never claims connectivity."""
    if not label.strip():
        raise ValidationError("название подключения обязательно", code="invalid_label")
    if len(label.strip()) > 120:
        raise ValidationError("название длиннее 120 символов", code="label_too_long")
    stored_endpoint = _validate_endpoint(endpoint)
    stored_ref = _validate_credentials_ref(credentials_ref)
    identifier = new_connection_id()
    now = utc_now_iso()
    capabilities = {
        "provider": "BCS",
        "official_api": False,
        "orders": False,
        "quotes": False,
        "positions": False,
        "reconciliation": False,
        "sandbox": False,
        "status_reason": PROVIDER_UNAVAILABLE_MESSAGE,
        "operator_note": note.strip() or None,
        "endpoint_verified": False,
        "created_by": actor,
        "requires_confirmation": [
            "официальный API и документация",
            "права доступа и лимиты",
            "сверка исполнения",
            "подтверждение реального режима",
        ],
    }
    with get_databases().oms.transaction() as tx:
        tx.execute(
            """
            INSERT INTO bcs_connections(connection_id, label, status, endpoint,
                                        credentials_ref, live_confirmed, capabilities,
                                        created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                identifier,
                label.strip(),
                "unconfigured",
                stored_endpoint,
                stored_ref,
                0,
                json.dumps(capabilities, ensure_ascii=False),
                now,
                now,
            ),
        )
    return get_connection(identifier)


def get_connection(connection_id: str, *, tx: sqlite3.Connection | None = None) -> ConnectionView:
    conn = tx if tx is not None else get_databases().oms.conn
    row = conn.execute(
        "SELECT * FROM bcs_connections WHERE connection_id=?", (connection_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(
            f"подключение БКС {connection_id} не найдено", code="connection_not_found"
        )
    return _view(row)


def list_connections(*, limit: int = 50, offset: int = 0) -> tuple[list[ConnectionView], int]:
    db = get_databases().oms
    rows = db.query_all(
        "SELECT * FROM bcs_connections ORDER BY created_at DESC, connection_id DESC"
        " LIMIT ? OFFSET ?",
        (limit, offset),
    )
    total = int(db.scalar("SELECT COUNT(*) FROM bcs_connections") or 0)
    return [_view(row) for row in rows], total


def disable_connection(connection_id: str, *, actor: str = "manual") -> ConnectionView:
    """Disable a placeholder record. Has no trading effect: none is possible."""
    get_connection(connection_id)
    now = utc_now_iso()
    with get_databases().oms.transaction() as tx:
        row = tx.execute(
            "SELECT capabilities FROM bcs_connections WHERE connection_id=?", (connection_id,)
        ).fetchone()
        capabilities = _json_dict(row["capabilities"])
        capabilities["disabled_by"] = actor
        capabilities["disabled_at"] = now
        tx.execute(
            "UPDATE bcs_connections SET status='disabled', live_confirmed=0, capabilities=?,"
            " updated_at=? WHERE connection_id=?",
            (json.dumps(capabilities, ensure_ascii=False), now, connection_id),
        )
    return get_connection(connection_id)


def connect(connection_id: str) -> None:
    """Always unavailable: there is no confirmed official API to connect to."""
    connection = get_connection(connection_id)
    raise ProviderUnavailableError(
        PROVIDER_UNAVAILABLE_MESSAGE,
        code="provider_unavailable",
        details={
            "connection_id": connection_id,
            "status": connection.status,
            "live_confirmed": False,
        },
    )


def trade(*_: Any, **__: Any) -> None:
    """Always unavailable. Present so no caller can mistake silence for success."""
    raise ProviderUnavailableError(PROVIDER_UNAVAILABLE_MESSAGE, code="provider_unavailable")


def capabilities() -> dict[str, Any]:
    return {
        "provider": "BCS",
        "live_available": False,
        "sandbox_available": False,
        "official_api_confirmed": False,
        "official_docs": "https://trade-api.bcs.ru/",
        "ai_portfolio_read": True,
        "message": PROVIDER_UNAVAILABLE_MESSAGE,
        "required_before_live": [
            "официальный API и документация",
            "права доступа и лимиты",
            "сверка исполнения",
            "подтверждение реального режима",
        ],
    }


__all__ = [
    "CONNECTION_STATUSES",
    "CREDENTIALS_MESSAGE",
    "PROVIDER_UNAVAILABLE_MESSAGE",
    "ConnectionView",
    "capabilities",
    "connect",
    "create_connection",
    "disable_connection",
    "get_connection",
    "list_connections",
    "trade",
]
