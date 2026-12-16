"""Paper order lifecycle: preview, submit, cancel, simulated fills.

State machine (only these transitions are legal; anything else is a 409)::

    new -> validated -> submitted -> partially_filled -> filled
                                  \\-> cancelled | rejected | expired | unknown

``unknown`` exists because a broker acknowledgement can be lost. An order is
moved to ``unknown`` explicitly (outbox / reconciliation path) and is never
silently resent: a resend decision belongs to an operator looking at
reconciliation output.

The client is untrusted. ``create_order`` recomputes the risk decision against
current DB state and compares the *recomputed* preview id with the one the
client submits; a mismatch, or any input change since the preview, is
``409 preview_stale``. Paper fills are simulations and are always marked
``fills.simulated = 1``.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

from ..db import get_databases
from ..errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from ..ids import content_hash
from ..ids import event_id as new_event_id
from ..ids import fill_id as new_fill_id
from ..ids import order_id as new_order_id
from ..timeutil import utc_now_iso
from . import ledger as ledger_mod
from .accounts import LIVE_DISABLED_MESSAGE, get_row, refresh_buying_power
from .ledger import KOPECK, ZERO, as_decimal, money_text
from .risk import RiskDecision, active_kill_switches, load_profile, preview_order

ORDER_STATUSES: Final[tuple[str, ...]] = (
    "new",
    "validated",
    "submitted",
    "partially_filled",
    "filled",
    "cancelled",
    "rejected",
    "expired",
    "unknown",
)

#: ``unknown`` is deliberately absent: it is not a conclusion, it needs a human.
TERMINAL_STATUSES: Final[frozenset[str]] = frozenset(
    {"filled", "cancelled", "rejected", "expired"}
)

OPEN_STATUSES: Final[frozenset[str]] = frozenset(
    {"new", "validated", "submitted", "partially_filled", "unknown"}
)

LEGAL_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "new": frozenset({"validated", "cancelled", "rejected", "expired"}),
    "validated": frozenset({"submitted", "cancelled", "rejected", "expired"}),
    "submitted": frozenset(
        {"partially_filled", "filled", "cancelled", "rejected", "expired", "unknown"}
    ),
    "partially_filled": frozenset(
        {"partially_filled", "filled", "cancelled", "rejected", "expired", "unknown"}
    ),
    "filled": frozenset(),
    "cancelled": frozenset(),
    "rejected": frozenset(),
    "expired": frozenset(),
    "unknown": frozenset({"submitted", "partially_filled", "filled", "cancelled", "rejected"}),
}

CANCELLABLE_STATUSES: Final[frozenset[str]] = frozenset(
    {"new", "validated", "submitted", "partially_filled"}
)

FILLABLE_STATUSES: Final[frozenset[str]] = frozenset({"submitted", "partially_filled"})

ORDER_TYPES: Final[tuple[str, ...]] = ("limit", "market")
TIME_IN_FORCE: Final[tuple[str, ...]] = ("day", "gtc", "ioc", "fok")


@dataclass(slots=True)
class OrderView:
    order_id: str
    client_order_id: str
    account_id: str
    instrument_id: str
    side: str
    order_type: str
    quantity: int
    price: str | None
    filled_quantity: int
    avg_fill_price: str | None
    status: str
    time_in_force: str
    reject_reason: str | None
    preview: dict[str, Any]
    risk_decision: dict[str, Any]
    source: str
    deployment_id: str | None
    model_id: str | None
    created_at: str
    updated_at: str

    @property
    def remaining_quantity(self) -> int:
        return max(0, self.quantity - self.filled_quantity)

    def as_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "client_order_id": self.client_order_id,
            "account_id": self.account_id,
            "instrument_id": self.instrument_id,
            "side": self.side,
            "order_type": self.order_type,
            "quantity": self.quantity,
            "remaining_quantity": self.remaining_quantity,
            "price": self.price,
            "filled_quantity": self.filled_quantity,
            "avg_fill_price": self.avg_fill_price,
            "status": self.status,
            "time_in_force": self.time_in_force,
            "reject_reason": self.reject_reason,
            "preview": self.preview,
            "risk_decision": self.risk_decision,
            "source": self.source,
            "deployment_id": self.deployment_id,
            "model_id": self.model_id,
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


def order_view(row: sqlite3.Row) -> OrderView:
    return OrderView(
        order_id=str(row["order_id"]),
        client_order_id=str(row["client_order_id"]),
        account_id=str(row["account_id"]),
        instrument_id=str(row["instrument_id"]),
        side=str(row["side"]),
        order_type=str(row["order_type"]),
        quantity=int(row["quantity"]),
        price=None if row["price"] is None else str(row["price"]),
        filled_quantity=int(row["filled_quantity"]),
        avg_fill_price=None if row["avg_fill_price"] is None else str(row["avg_fill_price"]),
        status=str(row["status"]),
        time_in_force=str(row["time_in_force"]),
        reject_reason=None if row["reject_reason"] is None else str(row["reject_reason"]),
        preview=_json_dict(row["preview"]),
        risk_decision=_json_dict(row["risk_decision"]),
        source=str(row["source"]),
        deployment_id=None if row["deployment_id"] is None else str(row["deployment_id"]),
        model_id=None if row["model_id"] is None else str(row["model_id"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def order_row(order_id: str, *, tx: sqlite3.Connection | None = None) -> sqlite3.Row:
    conn = tx if tx is not None else get_databases().oms.conn
    row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
    if row is None:
        raise NotFoundError(f"заявка {order_id} не найдена", code="order_not_found")
    return row


def get_order(order_id: str, *, tx: sqlite3.Connection | None = None) -> OrderView:
    return order_view(order_row(order_id, tx=tx))


def list_orders(
    *,
    account_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[OrderView], int]:
    """Newest first, ``order_id`` tie-breaker for a stable page."""
    db = get_databases().oms
    clauses: list[str] = []
    params: list[Any] = []
    if account_id:
        get_row(account_id)
        clauses.append("account_id=?")
        params.append(account_id)
    if status:
        if status not in ORDER_STATUSES:
            raise ValidationError(
                f"неизвестный статус заявки: {status}", code="invalid_order_status"
            )
        clauses.append("status=?")
        params.append(status)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.query_all(
        f"SELECT * FROM orders{where} ORDER BY created_at DESC, order_id DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    total = int(db.scalar(f"SELECT COUNT(*) FROM orders{where}", tuple(params)) or 0)
    return [order_view(row) for row in rows], total


# ---------------------------------------------------------------------------
# Preview tokens
# ---------------------------------------------------------------------------


def preview_fingerprint(
    *,
    account_id: str,
    instrument_id: str,
    side: str,
    quantity: int,
    order_type: str,
    price: Decimal | str | None,
    reference_price: Decimal | str | None,
    expert: bool,
    time_in_force: str = "day",
) -> str:
    """Hash of every order input: any change produces a different preview id."""
    canonical = json.dumps(
        {
            "account_id": account_id,
            "instrument_id": instrument_id,
            "side": side,
            "quantity": int(quantity),
            "order_type": order_type,
            "price": None if price is None else str(price),
            "reference_price": None if reference_price is None else str(reference_price),
            "expert": bool(expert),
            "time_in_force": time_in_force,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return content_hash(canonical, length=32)


def _account_state(account_id: str) -> dict[str, Any]:
    row = get_row(account_id)
    return {
        "status": str(row["status"]),
        "mode": str(row["mode"]),
        "kind": str(row["kind"]),
        "cash": str(row["cash"]),
        "buying_power": str(row["buying_power"]),
        "risk_profile_id": str(row["risk_profile_id"]),
        "kill_switches": [
            {"switch_id": item.switch_id, "scope": item.scope}
            for item in active_kill_switches(account_id)
        ],
    }


def preview_id_of(
    *,
    fingerprint: str,
    decision: RiskDecision,
    account_state: dict[str, Any],
) -> str:
    """Preview token = inputs + current risk context.

    Including the account context means a kill switch engaged, or a balance
    change, between preview and submit invalidates the token, so a submit can
    never ride on a superseded decision.
    """
    canonical = json.dumps(
        {
            "fingerprint": fingerprint,
            "account_state": account_state,
            "allowed": decision.allowed,
            "reasons": decision.reasons,
            "quantity": decision.quantity,
            "resolved_price": None
            if decision.resolved_price is None
            else money_text(decision.resolved_price),
            "limits": None if decision.limits is None else decision.limits.as_dict(),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return content_hash(canonical, length=32)


@dataclass(slots=True)
class PreviewResult:
    preview_id: str
    allowed: bool
    reasons: list[str]
    warnings: list[str]
    decision: RiskDecision
    order_inputs: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "preview_id": self.preview_id,
            "allowed": self.allowed,
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
            "decision": self.decision.as_dict(),
            "order": self.order_inputs,
            "note": (
                "Изменение любого поля заявки сбрасывает preview: "
                "сервер повторно проверит риск при отправке."
            ),
        }


def build_preview(
    *,
    account_id: str,
    instrument_id: str,
    side: str,
    quantity: int,
    order_type: str = "limit",
    price: Decimal | str | None = None,
    reference_price: Decimal | str | None = None,
    expert: bool = False,
    time_in_force: str = "day",
) -> PreviewResult:
    """Validate inputs and return a preview token plus the risk decision."""
    if not instrument_id.strip():
        raise ValidationError("instrument_id обязателен", code="invalid_instrument_id")
    if order_type not in ORDER_TYPES:
        raise ValidationError(
            "order_type должен быть limit или market", code="invalid_order_type"
        )
    if time_in_force not in TIME_IN_FORCE:
        raise ValidationError(
            "time_in_force должен быть day, gtc, ioc или fok", code="invalid_time_in_force"
        )
    has_price = price is not None and str(price).strip() != ""
    if order_type == "limit" and not has_price:
        raise ValidationError("для лимитной заявки цена обязательна", code="price_required")
    if order_type == "market" and has_price:
        raise ValidationError(
            "для рыночной заявки цена не задаётся: используйте reference_price",
            code="price_not_allowed",
        )
    account = get_row(account_id)
    if str(account["mode"]) == "live":
        raise ForbiddenError(LIVE_DISABLED_MESSAGE, code="live_disabled")

    decision = preview_order(
        account_id=account_id,
        instrument_id=instrument_id.strip(),
        side=side,
        quantity=quantity,
        order_type=order_type,
        price=price if has_price else None,
        reference_price=reference_price,
        expert=expert,
    )
    fingerprint = preview_fingerprint(
        account_id=account_id,
        instrument_id=instrument_id.strip(),
        side=side,
        quantity=quantity,
        order_type=order_type,
        price=price if has_price else None,
        reference_price=reference_price,
        expert=expert,
        time_in_force=time_in_force,
    )
    token = preview_id_of(
        fingerprint=fingerprint,
        decision=decision,
        account_state=_account_state(account_id),
    )
    return PreviewResult(
        preview_id=token,
        allowed=decision.allowed,
        reasons=decision.reasons,
        warnings=decision.warnings,
        decision=decision,
        order_inputs={
            "account_id": account_id,
            "instrument_id": instrument_id.strip(),
            "side": side,
            "requested_quantity": quantity,
            "quantity": decision.quantity,
            "order_type": order_type,
            "price": None if price is None else str(price),
            "reference_price": None if reference_price is None else str(reference_price),
            "time_in_force": time_in_force,
            "expert": bool(expert),
            "fingerprint": fingerprint,
        },
    )


# ---------------------------------------------------------------------------
# Transitions
# ---------------------------------------------------------------------------


def assert_transition(current: str, target: str) -> None:
    """Raise 409 unless ``current -> target`` is in the legal table."""
    if current not in LEGAL_TRANSITIONS:
        raise ValidationError(f"неизвестный статус заявки: {current}", code="invalid_order_status")
    if target not in ORDER_STATUSES:
        raise ValidationError(f"неизвестный статус заявки: {target}", code="invalid_order_status")
    if target == "partially_filled" and current == "partially_filled":
        return
    if target not in LEGAL_TRANSITIONS[current]:
        raise ConflictError(
            f"недопустимый переход состояния заявки: {current} → {target}",
            code="illegal_transition",
            details={"from": current, "to": target},
        )


def transition(
    order_id: str,
    target: str,
    *,
    tx: sqlite3.Connection | None = None,
    reject_reason: str | None = None,
    timestamp: str | None = None,
) -> OrderView:
    """Apply a state transition, validating legality first."""
    db = get_databases().oms
    conn = tx if tx is not None else db.conn
    now = timestamp or utc_now_iso()
    row = order_row(order_id, tx=conn)
    current = str(row["status"])
    assert_transition(current, target)
    conn.execute(
        "UPDATE orders SET status=?, reject_reason=?, updated_at=? WHERE order_id=?",
        (
            target,
            reject_reason if reject_reason is not None else row["reject_reason"],
            now,
            order_id,
        ),
    )
    return get_order(order_id, tx=conn)


def _log_risk_event(
    tx: sqlite3.Connection,
    *,
    account_id: str | None,
    kind: str,
    severity: str,
    message: str,
    detail: dict[str, Any],
    created_at: str,
) -> None:
    tx.execute(
        """
        INSERT INTO risk_events(event_id, account_id, kind, severity, message, detail, created_at)
        VALUES(?,?,?,?,?,?,?)
        """,
        (
            new_event_id(),
            account_id,
            kind,
            severity,
            message,
            json.dumps(detail, ensure_ascii=False),
            created_at,
        ),
    )


# ---------------------------------------------------------------------------
# Create / cancel
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CreateOrderRequest:
    account_id: str
    instrument_id: str
    side: str
    quantity: int
    order_type: str = "limit"
    price: Decimal | str | None = None
    reference_price: Decimal | str | None = None
    time_in_force: str = "day"
    client_order_id: str | None = None
    preview_id: str | None = None
    expert: bool = False
    source: str = "manual"
    deployment_id: str | None = None
    model_id: str | None = None


def create_order(request: CreateOrderRequest) -> OrderView:
    """Submit a paper order after re-validating the preview token server-side."""
    account = get_row(request.account_id)
    if str(account["mode"]) == "live":
        raise ForbiddenError(LIVE_DISABLED_MESSAGE, code="live_disabled")
    if str(account["kind"]) != "paper":
        raise ValidationError(
            "торговые заявки принимает только виртуальный (paper) счёт",
            code="not_paper_account",
        )
    if not (request.preview_id or "").strip():
        raise ConflictError(
            "отправка заявки требует подтверждённого preview (preview_id)",
            code="preview_required",
        )
    client_order_id = (request.client_order_id or "").strip()
    if not client_order_id:
        raise ValidationError(
            "client_order_id обязателен и уникален в пределах счёта",
            code="client_order_id_required",
        )
    if len(client_order_id) > 200:
        raise ValidationError(
            "client_order_id длиннее 200 символов", code="client_order_id_too_long"
        )

    fresh = build_preview(
        account_id=request.account_id,
        instrument_id=request.instrument_id,
        side=request.side,
        quantity=request.quantity,
        order_type=request.order_type,
        price=request.price,
        reference_price=request.reference_price,
        expert=request.expert,
        time_in_force=request.time_in_force,
    )
    if fresh.preview_id != request.preview_id:
        raise ConflictError(
            "preview устарел: изменились параметры заявки или состояние счёта. "
            "Запросите preview заново.",
            code="preview_stale",
            details={
                "submitted_preview_id": request.preview_id,
                "current_preview_id": fresh.preview_id,
            },
        )
    if not fresh.allowed:
        raise ConflictError(
            "заявка отклонена проверками риска: " + "; ".join(fresh.reasons),
            code="risk_rejected",
            details={
                "reasons": fresh.reasons,
                "checks": [check.as_dict() for check in fresh.decision.checks],
            },
        )
    decision = fresh.decision
    if decision.quantity <= 0:
        raise ConflictError(
            "после округления по лоту количество равно нулю", code="zero_quantity"
        )

    db = get_databases().oms
    now = utc_now_iso()
    identifier = new_order_id()
    existing = db.query_one(
        "SELECT order_id FROM orders WHERE account_id=? AND client_order_id=?",
        (request.account_id, client_order_id),
    )
    if existing is not None:
        raise ConflictError(
            "client_order_id уже использован на этом счёте",
            code="client_order_id_duplicate",
            details={"order_id": str(existing["order_id"])},
        )
    price_text = None if decision.resolved_price is None else money_text(decision.resolved_price)
    with db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO orders(order_id, client_order_id, account_id, instrument_id, side,
                               order_type, quantity, price, filled_quantity, avg_fill_price,
                               status, time_in_force, reject_reason, preview, risk_decision,
                               source, deployment_id, model_id, created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                identifier,
                client_order_id,
                request.account_id,
                request.instrument_id.strip(),
                request.side,
                request.order_type,
                decision.quantity,
                price_text,
                0,
                None,
                "new",
                request.time_in_force,
                None,
                json.dumps(fresh.as_dict(), ensure_ascii=False),
                json.dumps(decision.as_dict(), ensure_ascii=False),
                request.source,
                request.deployment_id,
                request.model_id,
                now,
                now,
            ),
        )
        transition(identifier, "validated", tx=tx, timestamp=now)
        transition(identifier, "submitted", tx=tx, timestamp=now)
        if decision.limits is not None:
            refresh_buying_power(
                request.account_id,
                max_gross_exposure=decision.limits.max_gross_exposure,
                tx=tx,
                timestamp=now,
            )
    return get_order(identifier)


def cancel_order(order_id: str, *, reason: str = "", actor: str = "manual") -> OrderView:
    """Cancel an order that has not reached a terminal state."""
    db = get_databases().oms
    now = utc_now_iso()
    with db.transaction() as tx:
        row = order_row(order_id, tx=tx)
        current = str(row["status"])
        if current not in CANCELLABLE_STATUSES:
            raise ConflictError(
                f"заявку в статусе «{current}» отменить нельзя",
                code="not_cancellable",
                details={"status": current},
            )
        updated = transition(order_id, "cancelled", tx=tx, timestamp=now)
        _log_risk_event(
            tx,
            account_id=str(row["account_id"]),
            kind="order_cancelled",
            severity="info",
            message=reason.strip() or "заявка отменена",
            detail={"order_id": order_id, "previous_status": current, "actor": actor},
            created_at=now,
        )
    return updated


def mark_unknown(order_id: str, *, reason: str) -> OrderView:
    """Explicitly mark an order whose broker outcome is not known.

    There is no resend here by design: reconciliation decides, and it reports
    ``unknown`` instead of guessing.
    """
    db = get_databases().oms
    now = utc_now_iso()
    with db.transaction() as tx:
        row = order_row(order_id, tx=tx)
        if str(row["status"]) not in {"submitted", "partially_filled"}:
            raise ConflictError(
                "в статус unknown переводятся только отправленные заявки",
                code="illegal_transition",
                details={"status": str(row["status"])},
            )
        updated = transition(order_id, "unknown", tx=tx, timestamp=now)
        _log_risk_event(
            tx,
            account_id=str(row["account_id"]),
            kind="order_unknown",
            severity="critical",
            message=reason.strip() or "исход заявки у брокера неизвестен",
            detail={"order_id": order_id},
            created_at=now,
        )
    return updated


# ---------------------------------------------------------------------------
# Fills
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class FillRequest:
    order_id: str
    quantity: int
    price: Decimal | str
    fee: Decimal | str = ZERO
    expert: bool = False
    actor: str = "manual"
    executed_at: str | None = None
    simulated: bool = True
    #: Set only when an expert intentionally books a fee other than the computed
    #: one; the difference is recorded, never applied silently.
    explicit_fee: bool = False


@dataclass(slots=True)
class FillResult:
    fill: dict[str, Any]
    order: OrderView
    realized_pnl: str
    cash_after: str


def _scenario_fee(*, side: str, notional: Decimal) -> Decimal:
    """Commission for one simulated fill, from the shared saved scenario.

    Manual execution is still *simulation*, so it must pay the same commission as
    research and paper. An explicit ``fee_bps`` in the risk profile (an expert
    override) is honoured first.
    """
    from ..research import fees as FEES
    from .risk import _active_fee_profile, parse_limits, profile_limits

    try:
        limits = parse_limits(profile_limits("default"), profile_id="default")
    except Exception:  # noqa: BLE001 - no profile row means "use the scenario"
        limits = None
    if limits is not None and limits.fee_bps > ZERO:
        return (notional * limits.fee_bps / Decimal("10000")).quantize(KOPECK)
    profile = _active_fee_profile()
    rate = (
        profile.buy_bps + profile.slippage_buy_bps
        if side == "buy"
        else profile.sell_bps + profile.slippage_sell_bps
    )
    return (notional * Decimal(str(rate)) / Decimal("10000")).quantize(KOPECK)


def apply_fill(request: FillRequest) -> FillResult:
    """Book a simulated fill: fill row, ledger entries, position, order status."""
    if not request.expert:
        raise ForbiddenError(
            "ручное исполнение — экспертный режим симуляции. "
            "Передайте expert=true, чтобы подтвердить, что это не реальная сделка.",
            code="expert_flag_required",
        )
    if request.quantity <= 0:
        raise ValidationError(
            "количество исполнения должно быть положительным", code="invalid_quantity"
        )
    price_value = as_decimal(request.price, field_name="price")
    if price_value <= ZERO:
        raise ValidationError("цена исполнения должна быть положительной", code="invalid_price")
    requested_fee = as_decimal(request.fee, field_name="fee")
    if requested_fee < ZERO:
        raise ValidationError("комиссия не может быть отрицательной", code="invalid_fee")
    # A manual fill used to book whatever fee the client sent, so a hand-entered
    # trade could be recorded with no commission at all (audit §4 «ручная
    # корректировка должна иметь отдельный режим и журнал»). The fee is now
    # computed server-side from the saved scenario; a deliberate override must be
    # flagged and is journalled, so the difference is never silent.
    preview_row = order_row(request.order_id)
    computed_fee = _scenario_fee(
        side=str(preview_row["side"]),
        notional=price_value * request.quantity,
    )
    manual_override = bool(request.explicit_fee) and requested_fee != computed_fee
    fee_value = requested_fee if manual_override else computed_fee

    db = get_databases().oms
    now = request.executed_at or utc_now_iso()
    with db.transaction() as tx:
        row = order_row(request.order_id, tx=tx)
        status = str(row["status"])
        if status not in FILLABLE_STATUSES:
            raise ConflictError(
                f"исполнение невозможно в статусе «{status}»",
                code="not_fillable",
                details={"status": status},
            )
        remaining = int(row["quantity"]) - int(row["filled_quantity"])
        if request.quantity > remaining:
            raise ValidationError(
                f"количество исполнения {request.quantity} превышает остаток {remaining}",
                code="fill_exceeds_remaining",
            )
        account_id = str(row["account_id"])
        instrument_id = str(row["instrument_id"])
        side = str(row["side"])
        try:
            trade = ledger_mod.apply_trade(
                account_id=account_id,
                instrument_id=instrument_id,
                side=side,
                quantity=request.quantity,
                price=price_value,
                fee=fee_value,
                reference_id=request.order_id,
                created_at=now,
                tx=tx,
            )
        except ValidationError as exc:
            transition(
                request.order_id, "rejected", tx=tx, reject_reason=exc.message, timestamp=now
            )
            raise ConflictError(exc.message, code=exc.code) from exc

        newly_filled = int(row["filled_quantity"]) + request.quantity
        previous_value = ZERO
        if row["avg_fill_price"] is not None:
            previous_value = as_decimal(str(row["avg_fill_price"])) * int(row["filled_quantity"])
        avg_price = (previous_value + price_value * request.quantity) / newly_filled
        identifier = new_fill_id()
        tx.execute(
            """
            INSERT INTO fills(fill_id, order_id, account_id, instrument_id, side, quantity,
                              price, fee, executed_at, simulated, detail)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                identifier,
                request.order_id,
                account_id,
                instrument_id,
                side,
                request.quantity,
                money_text(price_value),
                money_text(fee_value),
                now,
                1 if request.simulated else 0,
                json.dumps(
                    {
                        "actor": request.actor,
                        "expert": request.expert,
                        "source": "paper-simulation",
                        "fee_source": (
                            "expert_override" if manual_override else "fee_profile"
                        ),
                        "computed_fee": money_text(computed_fee),
                        "fee_difference": money_text(fee_value - computed_fee),
                        "ledger_entry_ids": trade.entry_ids,
                        "realized_pnl": money_text(trade.realized_pnl),
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        target = "filled" if newly_filled >= int(row["quantity"]) else "partially_filled"
        tx.execute(
            "UPDATE orders SET filled_quantity=?, avg_fill_price=?, updated_at=? WHERE order_id=?",
            (newly_filled, money_text(avg_price), now, request.order_id),
        )
        transition(request.order_id, target, tx=tx, timestamp=now)
        limits = load_profile(str(get_row(account_id, tx=tx)["risk_profile_id"]))
        refresh_buying_power(
            account_id,
            max_gross_exposure=limits.max_gross_exposure,
            tx=tx,
            timestamp=now,
        )
        order = get_order(request.order_id, tx=tx)
    return FillResult(
        fill={
            "fill_id": identifier,
            "order_id": request.order_id,
            "account_id": account_id,
            "instrument_id": instrument_id,
            "side": side,
            "quantity": request.quantity,
            "price": money_text(price_value),
            "fee": money_text(fee_value),
            "executed_at": now,
            "simulated": True,
            "ledger_entry_ids": trade.entry_ids,
            "detail": {
                "fee_source": "expert_override" if manual_override else "fee_profile",
                "computed_fee": money_text(computed_fee),
                "fee_difference": money_text(fee_value - computed_fee),
                "actor": request.actor,
            },
        },
        order=order,
        realized_pnl=money_text(trade.realized_pnl),
        cash_after=money_text(trade.cash_after),
    )


def _fill_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "fill_id": str(row["fill_id"]),
        "order_id": str(row["order_id"]),
        "account_id": str(row["account_id"]),
        "instrument_id": str(row["instrument_id"]),
        "side": str(row["side"]),
        "quantity": int(row["quantity"]),
        "price": str(row["price"]),
        "fee": str(row["fee"]),
        "executed_at": str(row["executed_at"]),
        "simulated": bool(row["simulated"]),
        "detail": _json_dict(row["detail"]),
    }


def fills_for_order(order_id: str) -> list[dict[str, Any]]:
    order_row(order_id)
    rows = get_databases().oms.query_all(
        "SELECT * FROM fills WHERE order_id=? ORDER BY executed_at, fill_id", (order_id,)
    )
    return [_fill_dict(row) for row in rows]


def list_fills(
    *, account_id: str | None = None, limit: int = 50, offset: int = 0
) -> tuple[list[dict[str, Any]], int]:
    db = get_databases().oms
    if account_id:
        get_row(account_id)
        rows = db.query_all(
            "SELECT * FROM fills WHERE account_id=? ORDER BY executed_at DESC, fill_id DESC"
            " LIMIT ? OFFSET ?",
            (account_id, limit, offset),
        )
        total = int(
            db.scalar("SELECT COUNT(*) FROM fills WHERE account_id=?", (account_id,)) or 0
        )
    else:
        rows = db.query_all(
            "SELECT * FROM fills ORDER BY executed_at DESC, fill_id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        total = int(db.scalar("SELECT COUNT(*) FROM fills") or 0)
    return [_fill_dict(row) for row in rows], total


__all__ = [
    "CANCELLABLE_STATUSES",
    "FILLABLE_STATUSES",
    "LEGAL_TRANSITIONS",
    "OPEN_STATUSES",
    "ORDER_STATUSES",
    "ORDER_TYPES",
    "TERMINAL_STATUSES",
    "TIME_IN_FORCE",
    "CreateOrderRequest",
    "FillRequest",
    "FillResult",
    "OrderView",
    "PreviewResult",
    "apply_fill",
    "assert_transition",
    "build_preview",
    "cancel_order",
    "create_order",
    "fills_for_order",
    "get_order",
    "list_fills",
    "list_orders",
    "mark_unknown",
    "order_row",
    "order_view",
    "preview_fingerprint",
    "preview_id_of",
    "transition",
]
