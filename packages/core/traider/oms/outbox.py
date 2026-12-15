"""Transactional outbox for broker intents.

The product never places a real order. The outbox is the *durable staging
area* a future broker worker would drain, and it is deliberately conservative:

* an intent is created in the same transaction as the local order, so a crash
  cannot produce "order without intent" or the reverse;
* ``claim`` hands one intent to one worker and increments ``attempts``;
* when the outcome of a send is not known, ``mark_unknown`` records that
  honestly — reconciliation reports it and **never resends blindly**;
* ``apply_fills`` books simulated fills through the normal ledger path.

Statuses: ``pending → claimed → acked | unknown | cancelled``. Only one worker
may hold a claim; a second claim returns nothing instead of double-sending.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final

from ..db import get_databases
from ..errors import ConflictError, NotFoundError, ProviderUnavailableError, ValidationError
from ..ids import event_id as new_event_id
from ..ids import intent_id as new_intent_id
from ..timeutil import utc_now_iso
from .accounts import LIVE_DISABLED_MESSAGE, get_row
from .ledger import ZERO
from .orders import (
    FillRequest,
    OrderView,
    apply_fill,
    mark_unknown,
    order_row,
)

INTENT_STATUSES: Final[tuple[str, ...]] = (
    "pending",
    "claimed",
    "acked",
    "unknown",
    "cancelled",
    "failed",
)

LEGAL_INTENT_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "pending": frozenset({"claimed", "cancelled", "failed"}),
    "claimed": frozenset({"acked", "unknown", "cancelled", "failed"}),
    "acked": frozenset({"unknown"}),
    "unknown": frozenset({"acked", "cancelled", "failed"}),
    "cancelled": frozenset(),
    "failed": frozenset({"pending"}),
}

BCS_UNAVAILABLE_MESSAGE: Final[str] = (
    "Официальный API БКС не подтверждён: подключение и реальная торговля недоступны. "
    "Заявки в outbox остаются локальными и не отправляются брокеру."
)


@dataclass(slots=True)
class IntentView:
    intent_id: str
    account_id: str
    client_order_id: str
    status: str
    intent: dict[str, Any]
    attempts: int
    last_error: str | None
    claimed_by: str | None
    claimed_at: str | None
    broker_ref: str | None
    created_at: str
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "account_id": self.account_id,
            "client_order_id": self.client_order_id,
            "status": self.status,
            "intent": self.intent,
            "attempts": self.attempts,
            "last_error": self.last_error,
            "claimed_by": self.claimed_by,
            "claimed_at": self.claimed_at,
            "broker_ref": self.broker_ref,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _intent_view(row: sqlite3.Row) -> IntentView:
    return IntentView(
        intent_id=str(row["intent_id"]),
        account_id=str(row["account_id"]),
        client_order_id=str(row["client_order_id"]),
        status=str(row["status"]),
        intent=_json_dict(row["intent"]),
        attempts=int(row["attempts"]),
        last_error=None if row["last_error"] is None else str(row["last_error"]),
        claimed_by=None if row["claimed_by"] is None else str(row["claimed_by"]),
        claimed_at=None if row["claimed_at"] is None else str(row["claimed_at"]),
        broker_ref=None if row["broker_ref"] is None else str(row["broker_ref"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def get_intent(intent_id: str, *, tx: sqlite3.Connection | None = None) -> IntentView:
    conn = tx if tx is not None else get_databases().oms.conn
    row = conn.execute("SELECT * FROM outbox_intents WHERE intent_id=?", (intent_id,)).fetchone()
    if row is None:
        raise NotFoundError(f"намерение {intent_id} не найдено", code="intent_not_found")
    return _intent_view(row)


def _transition(
    intent_id: str,
    target: str,
    *,
    tx: sqlite3.Connection,
    timestamp: str,
    claimed_by: str | None = None,
    claimed_at: str | None = None,
    last_error: str | None = None,
    broker_ref: str | None = None,
    bump_attempts: bool = False,
) -> None:
    row = tx.execute(
        "SELECT status, claimed_by, claimed_at, last_error, broker_ref, attempts"
        " FROM outbox_intents WHERE intent_id=?",
        (intent_id,),
    ).fetchone()
    if row is None:
        raise NotFoundError(f"намерение {intent_id} не найдено", code="intent_not_found")
    current = str(row["status"])
    if target not in LEGAL_INTENT_TRANSITIONS.get(current, frozenset()):
        raise ConflictError(
            f"недопустимый переход намерения: {current} → {target}",
            code="illegal_intent_transition",
            details={"from": current, "to": target},
        )
    tx.execute(
        """
        UPDATE outbox_intents
        SET status=?, claimed_by=?, claimed_at=?, last_error=?, broker_ref=?,
            attempts=attempts+?, updated_at=?
        WHERE intent_id=?
        """,
        (
            target,
            claimed_by if claimed_by is not None else row["claimed_by"],
            claimed_at if claimed_at is not None else row["claimed_at"],
            last_error if last_error is not None else row["last_error"],
            broker_ref if broker_ref is not None else row["broker_ref"],
            1 if bump_attempts else 0,
            timestamp,
            intent_id,
        ),
    )


@dataclass(slots=True)
class IntentRequest:
    account_id: str
    client_order_id: str
    quantity: int
    side: str
    instrument_id: str
    price: Decimal | str | None = None
    order_type: str = "limit"
    order_id: str | None = None
    deployment_id: str | None = None
    model_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def create_intent(request: IntentRequest) -> IntentView:
    """Stage a broker intent. Live accounts are refused, never staged silently."""
    account = get_row(request.account_id)
    if str(account["mode"]) == "live":
        raise ProviderUnavailableError(LIVE_DISABLED_MESSAGE, code="live_disabled")
    client_order_id = request.client_order_id.strip()
    if not client_order_id:
        raise ValidationError("client_order_id обязателен", code="client_order_id_required")
    if request.quantity <= 0:
        raise ValidationError("количество должно быть положительным", code="invalid_quantity")
    if request.side not in {"buy", "sell"}:
        raise ValidationError("side должен быть buy или sell", code="invalid_side")
    if request.order_id is not None:
        order_row(request.order_id)  # 404 when unknown; intent must reference a real order

    db = get_databases().oms
    now = utc_now_iso()
    existing = db.query_one(
        "SELECT * FROM outbox_intents WHERE account_id=? AND client_order_id=?",
        (request.account_id, client_order_id),
    )
    if existing is not None:
        # Same (account, client_order_id) is the same intent; return it unchanged
        # so a retried outbox write cannot double-send.
        return _intent_view(existing)

    payload = {
        "order_id": request.order_id,
        "instrument_id": request.instrument_id.strip(),
        "side": request.side,
        "quantity": int(request.quantity),
        "order_type": request.order_type,
        "price": None if request.price is None else str(request.price),
        "deployment_id": request.deployment_id,
        "model_id": request.model_id,
        "transport": "local-only",
        "broker_capability": "unconfirmed",
        **request.extra,
    }
    identifier = new_intent_id()
    with db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO outbox_intents(intent_id, account_id, client_order_id, status, intent,
                                       attempts, last_error, claimed_by, claimed_at, broker_ref,
                                       created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                identifier,
                request.account_id,
                client_order_id,
                "pending",
                json.dumps(payload, ensure_ascii=False),
                0,
                None,
                None,
                None,
                None,
                now,
                now,
            ),
        )
    return get_intent(identifier)


def claim(account_id: str, *, worker: str, limit: int = 1) -> list[IntentView]:
    """Claim up to ``limit`` pending intents for one worker (oldest first)."""
    get_row(account_id)
    if not worker.strip():
        raise ValidationError("worker обязателен", code="invalid_worker")
    if limit < 1 or limit > 50:
        raise ValidationError("limit должен быть от 1 до 50", code="invalid_limit")
    db = get_databases().oms
    now = utc_now_iso()
    claimed: list[IntentView] = []
    with db.transaction() as tx:
        rows = tx.execute(
            """
            SELECT intent_id FROM outbox_intents
            WHERE account_id=? AND status='pending'
            ORDER BY created_at, intent_id LIMIT ?
            """,
            (account_id, limit),
        ).fetchall()
        for row in rows:
            intent_id = str(row["intent_id"])
            _transition(
                intent_id,
                "claimed",
                tx=tx,
                timestamp=now,
                claimed_by=worker.strip(),
                claimed_at=now,
                bump_attempts=True,
            )
            claimed.append(get_intent(intent_id, tx=tx))
    return claimed


def ack(
    intent_id: str, *, broker_ref: str, note: str = "", actor: str = "worker"
) -> IntentView:
    """Record a broker acknowledgement. No network call is made here."""
    if not broker_ref.strip():
        raise ValidationError(
            "broker_ref обязателен: подтверждение без ссылки брокера не принимается",
            code="broker_ref_required",
        )
    db = get_databases().oms
    now = utc_now_iso()
    with db.transaction() as tx:
        _transition(
            intent_id,
            "acked",
            tx=tx,
            timestamp=now,
            broker_ref=broker_ref.strip(),
        )
        tx.execute(
            """
            INSERT INTO risk_events(event_id, account_id, kind, severity, message, detail, created_at)
            VALUES(?,?,?,?,?,?,?)
            """,
            (
                new_event_id(),
                str(
                    tx.execute(
                        "SELECT account_id FROM outbox_intents WHERE intent_id=?", (intent_id,)
                    ).fetchone()["account_id"]
                ),
                "outbox_acked",
                "info",
                note.strip() or "намерение подтверждено",
                json.dumps({"intent_id": intent_id, "broker_ref": broker_ref, "actor": actor}),
                now,
            ),
        )
    return get_intent(intent_id)


def mark_intent_unknown(intent_id: str, *, reason: str, actor: str = "worker") -> IntentView:
    """Record an undetermined send outcome. Never marked as success."""
    if not reason.strip():
        raise ValidationError(
            "причина неопределённого статуса обязательна", code="reason_required"
        )
    db = get_databases().oms
    now = utc_now_iso()
    with db.transaction() as tx:
        intent = get_intent(intent_id, tx=tx)
        _transition(
            intent_id, "unknown", tx=tx, timestamp=now, last_error=reason.strip()
        )
        order_id = intent.intent.get("order_id")
        tx.execute(
            """
            INSERT INTO risk_events(event_id, account_id, kind, severity, message, detail, created_at)
            VALUES(?,?,?,?,?,?,?)
            """,
            (
                new_event_id(),
                intent.account_id,
                "outbox_unknown",
                "critical",
                reason.strip(),
                json.dumps({"intent_id": intent_id, "order_id": order_id}, ensure_ascii=False),
                now,
            ),
        )
    if isinstance(order_id, str) and order_id:
        try:
            mark_unknown(order_id, reason=reason.strip())
        except (ConflictError, NotFoundError):
            # Order already in a state where "unknown" is not applicable; the
            # intent-level record above is the authoritative audit trail.
            pass
    return get_intent(intent_id)


def cancel_intent(intent_id: str, *, reason: str = "", actor: str = "manual") -> IntentView:
    """Cancel an intent that has not been acknowledged by a broker."""
    db = get_databases().oms
    now = utc_now_iso()
    with db.transaction() as tx:
        _transition(
            intent_id,
            "cancelled",
            tx=tx,
            timestamp=now,
            last_error=reason.strip() or None,
        )
        row = tx.execute(
            "SELECT account_id FROM outbox_intents WHERE intent_id=?", (intent_id,)
        ).fetchone()
        tx.execute(
            """
            INSERT INTO risk_events(event_id, account_id, kind, severity, message, detail, created_at)
            VALUES(?,?,?,?,?,?,?)
            """,
            (
                new_event_id(),
                str(row["account_id"]),
                "outbox_cancelled",
                "info",
                reason.strip() or "намерение отменено",
                json.dumps({"intent_id": intent_id, "actor": actor}, ensure_ascii=False),
                now,
            ),
        )
    return get_intent(intent_id)


@dataclass(slots=True)
class FillBatchItem:
    quantity: int
    price: Decimal | str
    fee: Decimal | str = ZERO
    executed_at: str | None = None


def apply_fills(
    intent_id: str,
    *,
    fills: list[FillBatchItem],
    expert: bool = False,
    actor: str = "worker",
) -> dict[str, Any]:
    """Book simulated fills for the order referenced by an intent.

    Real broker fills do not exist yet, so this path is expert-only and marks
    ``simulated=1`` on every fill row.
    """
    intent = get_intent(intent_id)
    if intent.status == "cancelled":
        raise ConflictError("намерение отменено: исполнения не применяются", code="intent_cancelled")
    order_id = intent.intent.get("order_id")
    if not isinstance(order_id, str) or not order_id:
        raise ValidationError(
            "намерение не связано с локальной заявкой: применять исполнения некуда",
            code="intent_without_order",
        )
    if not fills:
        raise ValidationError("список исполнений пуст", code="empty_fills")
    if not expert:
        from ..errors import ForbiddenError

        raise ForbiddenError(
            "применение исполнений — экспертный режим симуляции; передайте expert=true",
            code="expert_flag_required",
        )
    # ``apply_fill`` owns its transaction, so each fill is booked sequentially
    # rather than nested inside an outer write lock.
    applied: list[dict[str, Any]] = []
    order: OrderView | None = None
    for item in fills:
        result = apply_fill(
            FillRequest(
                order_id=order_id,
                quantity=item.quantity,
                price=item.price,
                fee=item.fee,
                expert=True,
                actor=actor,
                executed_at=item.executed_at,
                simulated=True,
            )
        )
        applied.append(result.fill)
        order = result.order
    now = utc_now_iso()
    with get_databases().oms.transaction() as tx:
        tx.execute(
            "UPDATE outbox_intents SET updated_at=? WHERE intent_id=?", (now, intent_id)
        )
    return {
        "intent_id": intent_id,
        "order_id": order_id,
        "fills": applied,
        "order_status": None if order is None else order.status,
        "simulated": True,
        "note": "Исполнения смоделированы локально и помечены simulated=1.",
    }


@dataclass(slots=True)
class ReconcileEntry:
    intent_id: str
    account_id: str
    client_order_id: str
    intent_status: str
    order_id: str | None
    order_status: str | None
    verdict: str
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "account_id": self.account_id,
            "client_order_id": self.client_order_id,
            "intent_status": self.intent_status,
            "order_id": self.order_id,
            "order_status": self.order_status,
            "verdict": self.verdict,
            "detail": self.detail,
        }


def reconcile(account_id: str | None = None, *, limit: int = 200) -> dict[str, Any]:
    """Match intents to local orders by ``client_order_id``.

    The verdict is one of ``consistent``, ``missing_order``, ``state_mismatch``,
    ``unknown``, ``cancelled``. ``unknown`` means the broker state cannot be
    established — the report says so and requires a manual decision; nothing is
    resent.
    """
    db = get_databases().oms
    if account_id:
        get_row(account_id)
        rows = db.query_all(
            "SELECT * FROM outbox_intents WHERE account_id=? ORDER BY created_at, intent_id LIMIT ?",
            (account_id, limit),
        )
    else:
        rows = db.query_all(
            "SELECT * FROM outbox_intents ORDER BY created_at, intent_id LIMIT ?", (limit,)
        )
    entries: list[ReconcileEntry] = []
    counts: dict[str, int] = {}
    for row in rows:
        view = _intent_view(row)
        order = db.query_one(
            "SELECT * FROM orders WHERE account_id=? AND client_order_id=?",
            (view.account_id, view.client_order_id),
        )
        if view.status == "unknown":
            verdict, detail = (
                "unknown",
                "исход отправки неизвестен: требуется ручное решение, автоматическая "
                "повторная отправка запрещена",
            )
        elif view.status == "cancelled":
            verdict, detail = ("cancelled", "намерение отменено до подтверждения брокера")
        elif order is None:
            verdict, detail = (
                "missing_order",
                "намерение есть, локальная заявка отсутствует: восстановление вручную",
            )
        elif view.status == "acked":
            verdict, detail = (
                "consistent",
                "намерение подтверждено брокером, локальная заявка найдена",
            )
        elif view.status in {"pending", "claimed"}:
            verdict, detail = (
                "consistent",
                "намерение ещё не подтверждено; локальная заявка на месте",
            )
        else:
            verdict, detail = ("state_mismatch", f"статус намерения {view.status}")
        counts[verdict] = counts.get(verdict, 0) + 1
        entries.append(
            ReconcileEntry(
                intent_id=view.intent_id,
                account_id=view.account_id,
                client_order_id=view.client_order_id,
                intent_status=view.status,
                order_id=None if order is None else str(order["order_id"]),
                order_status=None if order is None else str(order["status"]),
                verdict=verdict,
                detail=detail,
            )
        )
    needs_manual = [item for item in entries if item.verdict in {"unknown", "missing_order"}]
    return {
        "account_id": account_id,
        "entries": [item.as_dict() for item in entries],
        "counts": counts,
        "needs_manual": len(needs_manual),
        "auto_fix_applied": False,
        "note": (
            "Сверка только отчёт: расхождения и неопределённые исходы требуют ручного "
            "решения. Автоматическая повторная отправка не выполняется."
        ),
    }


def status(account_id: str) -> dict[str, Any]:
    """Counts per intent status plus the broker capability statement."""
    get_row(account_id)
    db = get_databases().oms
    rows = db.query_all(
        "SELECT status, COUNT(*) AS total FROM outbox_intents WHERE account_id=? GROUP BY status",
        (account_id,),
    )
    counts = {str(row["status"]): int(row["total"]) for row in rows}
    for known in INTENT_STATUSES:
        counts.setdefault(known, 0)
    return {
        "account_id": account_id,
        "counts": counts,
        "pending": counts.get("pending", 0),
        "unknown": counts.get("unknown", 0),
        "transport": "local-only",
        "broker": "BCS",
        "broker_capability": "unconfirmed",
        "live_enabled": False,
        "message": BCS_UNAVAILABLE_MESSAGE,
    }


def kill_switch_engage(
    *, account_id: str | None, reason: str, actor: str = "manual"
) -> dict[str, Any]:
    """Outbox-side trading halt: no new intents are claimable for the account."""
    from .risk import set_kill_switch

    switch = set_kill_switch(account_id=account_id, reason=reason, actor=actor)
    pending_cancelled = 0
    if account_id:
        db = get_databases().oms
        with db.transaction() as tx:
            rows = tx.execute(
                "SELECT intent_id FROM outbox_intents WHERE account_id=? AND status='pending'",
                (account_id,),
            ).fetchall()
            now = utc_now_iso()
            for row in rows:
                tx.execute(
                    "UPDATE outbox_intents SET status='cancelled', last_error=?, updated_at=?"
                    " WHERE intent_id=?",
                    ("остановка торговли: намерение снято", now, str(row["intent_id"])),
                )
                pending_cancelled += 1
    return {
        "switch": {
            "switch_id": switch.switch_id,
            "account_id": switch.account_id,
            "scope": switch.scope,
            "active": switch.active,
            "reason": switch.reason,
            "actor": switch.actor,
            "created_at": switch.created_at,
        },
        "pending_intents_cancelled": pending_cancelled,
        "positions_closed": False,
        "note": (
            "Остановка блокирует только новые заявки и снимает ещё не отправленные "
            "намерения. Позиции не закрываются автоматически."
        ),
    }


def list_intents(
    *,
    account_id: str | None = None,
    status_filter: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[IntentView], int]:
    db = get_databases().oms
    clauses: list[str] = []
    params: list[Any] = []
    if account_id:
        get_row(account_id)
        clauses.append("account_id=?")
        params.append(account_id)
    if status_filter:
        if status_filter not in INTENT_STATUSES:
            raise ValidationError(
                f"неизвестный статус намерения: {status_filter}", code="invalid_intent_status"
            )
        clauses.append("status=?")
        params.append(status_filter)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.query_all(
        f"SELECT * FROM outbox_intents{where} ORDER BY created_at DESC, intent_id DESC"
        " LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    total = int(db.scalar(f"SELECT COUNT(*) FROM outbox_intents{where}", tuple(params)) or 0)
    return [_intent_view(row) for row in rows], total


__all__ = [
    "BCS_UNAVAILABLE_MESSAGE",
    "INTENT_STATUSES",
    "LEGAL_INTENT_TRANSITIONS",
    "FillBatchItem",
    "IntentRequest",
    "IntentView",
    "ReconcileEntry",
    "ack",
    "apply_fills",
    "cancel_intent",
    "claim",
    "create_intent",
    "get_intent",
    "kill_switch_engage",
    "list_intents",
    "mark_intent_unknown",
    "reconcile",
    "status",
]
