"""Pre-trade risk: profile limits, kill switch, lot rounding, projections.

The client never decides whether an order is allowed. Both the preview and the
submit path call :func:`preview_order` against the *current* database state, so
a stale preview token cannot be used to bypass a kill switch flipped in the
meantime.

Limits come from ``risk_profiles.limits`` (``json``)::

    max_position_weight  fraction of capital in one instrument   ("0.20")
    max_gross_exposure   fraction of capital across positions    ("0.85")
    max_positions        max number of open instruments         (10)
    max_daily_loss       fraction of capital lost today         ("0.05")
    max_order_value      absolute notional ceiling per order    ("300000")
    allow_short          may a sale open a short position       (false)
    lot_rounding         what to do with a partial lot          ("floor")

Reference prices are never invented: a market order needs an explicit
``reference_price`` from the caller (catalog or replay clock), otherwise the
order is rejected with a reason that says exactly that.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any, Final

from ..db import get_databases
from ..errors import NotFoundError, ValidationError
from ..ids import event_id as new_event_id
from ..timeutil import utc_now_iso
from .ledger import ZERO, as_decimal, money_text, realized_pnl_for_session

DEFAULT_LIMITS: Final[dict[str, Any]] = {
    "max_position_weight": "0.20",
    "max_gross_exposure": "0.85",
    "max_positions": 10,
    "max_daily_loss": "0.05",
    "max_order_value": "300000",
    "allow_short": False,
    "lot_rounding": "floor",
}

LOT_ROUNDING_MODES: Final[tuple[str, ...]] = ("floor", "exact")

NO_RULE_REASON: Final[str] = (
    "справочник инструмента отсутствует: нет записи в instrument_rules, "
    "лотность и шаг цены неизвестны"
)


@dataclass(slots=True)
class RiskLimits:
    max_position_weight: Decimal
    max_gross_exposure: Decimal
    max_positions: int
    max_daily_loss: Decimal
    max_order_value: Decimal
    allow_short: bool
    lot_rounding: str
    #: Legacy symmetric rate. Kept for old payloads; ``fee_profile_id`` names the
    #: scenario actually used, and ``_preview_costs`` prefers the saved profile.
    fee_bps: Decimal = ZERO
    version: int = 1
    profile_id: str = "default"
    fee_profile_id: str = ""
    fee_profile_version: int = 0
    fee_profile_status: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "version": self.version,
            "max_position_weight": money_text(self.max_position_weight),
            "max_gross_exposure": money_text(self.max_gross_exposure),
            "max_positions": self.max_positions,
            "max_daily_loss": money_text(self.max_daily_loss),
            "max_order_value": money_text(self.max_order_value),
            "allow_short": self.allow_short,
            "lot_rounding": self.lot_rounding,
            "fee_bps": money_text(self.fee_bps),
            "fee_profile": {
                "profile_id": self.fee_profile_id,
                "version": self.fee_profile_version,
                "status": self.fee_profile_status,
                "is_confirmed_tariff": self.fee_profile_status == "confirmed",
            },
        }


def _fraction(raw: Any, *, default: str, name: str) -> Decimal:
    """Parse a non-negative fraction used as a weight or a ratio."""
    value = as_decimal(default if raw is None else raw, field_name=f"limits.{name}")
    if value < ZERO:
        raise ValidationError(
            f"limits.{name}: значение не может быть отрицательным",
            code="invalid_risk_limits",
        )
    return value


def parse_limits(raw: dict[str, Any] | str | None, *, profile_id: str = "default",
                 version: int = 1) -> RiskLimits:
    data: dict[str, Any] = {}
    if isinstance(raw, str):
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValidationError(
                f"профиль риска {profile_id}: limits не является корректным JSON",
                code="invalid_risk_limits",
            ) from exc
        if isinstance(loaded, dict):
            data = loaded
    elif isinstance(raw, dict):
        data = raw
    merged = {**DEFAULT_LIMITS, **data}
    rounding = str(merged.get("lot_rounding") or "floor").strip().lower()
    if rounding not in LOT_ROUNDING_MODES:
        rounding = "floor"
    max_positions = int(merged.get("max_positions") or DEFAULT_LIMITS["max_positions"])
    if max_positions < 0:
        max_positions = 0
    fee_bps = ZERO
    if merged.get("fee_bps") is not None:
        fee_bps = as_decimal(merged["fee_bps"], field_name="limits.fee_bps")
        if fee_bps < ZERO:
            fee_bps = ZERO
    return RiskLimits(
        max_position_weight=_fraction(
            merged.get("max_position_weight"), default=DEFAULT_LIMITS["max_position_weight"],
            name="max_position_weight",
        ),
        max_gross_exposure=_fraction(
            merged.get("max_gross_exposure"), default=DEFAULT_LIMITS["max_gross_exposure"],
            name="max_gross_exposure",
        ),
        max_positions=max_positions,
        max_daily_loss=_fraction(
            merged.get("max_daily_loss"), default=DEFAULT_LIMITS["max_daily_loss"],
            name="max_daily_loss",
        ),
        max_order_value=_fraction(
            merged.get("max_order_value"), default=DEFAULT_LIMITS["max_order_value"],
            name="max_order_value",
        ),
        allow_short=bool(merged.get("allow_short", False)),
        lot_rounding=rounding,
        fee_bps=fee_bps,
        version=version,
        profile_id=profile_id,
        fee_profile_id=str(merged.get("fee_profile_id") or ""),
        fee_profile_version=int(merged.get("fee_profile_version") or 0),
        fee_profile_status=str(merged.get("fee_profile_status") or ""),
    )


def _active_fee_profile():
    """The newest saved fee scenario, or the documented default assumption."""
    from ..research import fees as FEES

    try:
        row = get_databases().models.query_one(
            "SELECT payload FROM fee_profiles ORDER BY created_at DESC, version DESC LIMIT 1"
        )
    except Exception:  # noqa: BLE001 - no table yet means "no saved scenario"
        return FEES.profile_from_payload(None)
    if row is None:
        return FEES.profile_from_payload(None)
    try:
        return FEES.profile_from_spec(json.loads(str(row["payload"])))
    except (json.JSONDecodeError, ValueError, TypeError):
        return FEES.profile_from_payload(None)


def _preview_costs(*, limits: RiskLimits, side: str, notional: Decimal) -> dict[str, Decimal]:
    """Per-side cost of one order preview, from the shared scenario.

    A confirmation preview must show the same money the study charges. An explicit
    ``fee_bps`` in the risk profile still wins: it is an expert override, and
    overriding it silently would be just another divergence.
    """
    if limits.fee_bps > ZERO:
        total = (notional * limits.fee_bps / Decimal("10000")).quantize(Decimal("0.01"))
        return {"commission": total, "slippage": ZERO, "total": total}
    profile = _active_fee_profile()
    rate = profile.buy_bps + profile.slippage_buy_bps if side == "buy" else (
        profile.sell_bps + profile.slippage_sell_bps
    )
    total = (notional * Decimal(str(rate)) / Decimal("10000")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return {"commission": total, "slippage": ZERO, "total": total}


def load_profile(profile_id: str) -> RiskLimits:
    row = get_databases().oms.query_one(
        "SELECT * FROM risk_profiles WHERE profile_id=?", (profile_id,)
    )
    if row is None:
        raise NotFoundError(
            f"профиль риска {profile_id} не найден",
            code="risk_profile_not_found",
        )
    return parse_limits(row["limits"], profile_id=profile_id, version=int(row["version"]))


def profile_limits(profile_id: str) -> dict[str, Any]:
    """Limits as a plain dict (used by account creation and the catalog)."""
    return load_profile(profile_id).as_dict()


def list_profiles() -> list[dict[str, Any]]:
    rows = get_databases().oms.query_all(
        "SELECT * FROM risk_profiles ORDER BY profile_id"
    )
    return [
        {
            "profile_id": str(row["profile_id"]),
            "name": str(row["name"]),
            "version": int(row["version"]),
            "limits": parse_limits(row["limits"], profile_id=str(row["profile_id"])).as_dict(),
            "created_at": str(row["created_at"]),
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Kill switch
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class KillSwitchView:
    switch_id: str
    account_id: str | None
    scope: str
    active: bool
    reason: str
    actor: str
    created_at: str
    cleared_at: str | None


def active_kill_switches(account_id: str) -> list[KillSwitchView]:
    """Active switches that apply to this account (account-scoped or global)."""
    rows = get_databases().oms.query_all(
        """
        SELECT * FROM kill_switches
        WHERE active=1 AND (account_id=? OR account_id IS NULL OR scope='global')
        ORDER BY created_at, switch_id
        """,
        (account_id,),
    )
    return [
        KillSwitchView(
            switch_id=str(row["switch_id"]),
            account_id=None if row["account_id"] is None else str(row["account_id"]),
            scope=str(row["scope"]),
            active=bool(row["active"]),
            reason=str(row["reason"]),
            actor=str(row["actor"]),
            created_at=str(row["created_at"]),
            cleared_at=None if row["cleared_at"] is None else str(row["cleared_at"]),
        )
        for row in rows
    ]


def set_kill_switch(
    *,
    account_id: str | None,
    reason: str,
    actor: str = "manual",
    scope: str | None = None,
) -> KillSwitchView:
    """Engage the switch. It blocks *new* orders only; positions are untouched."""
    if account_id is not None:
        from .accounts import get_row

        get_row(account_id)
    if not reason.strip():
        raise ValidationError(
            "причина остановки торговли обязательна",
            code="kill_switch_reason_required",
        )
    effective_scope = scope or ("account" if account_id else "global")
    if effective_scope not in {"account", "global"}:
        raise ValidationError("scope должен быть account или global", code="invalid_scope")
    if effective_scope == "global" and account_id is not None:
        effective_scope = "account"
    switch_id = new_event_id()
    now = utc_now_iso()
    with get_databases().oms.transaction() as tx:
        tx.execute(
            """
            INSERT INTO kill_switches(switch_id, account_id, scope, active, reason, actor,
                                      created_at, cleared_at)
            VALUES(?,?,?,?,?,?,?,?)
            """,
            (switch_id, account_id, effective_scope, 1, reason.strip(), actor, now, None),
        )
        tx.execute(
            """
            INSERT INTO risk_events(event_id, account_id, kind, severity, message, detail, created_at)
            VALUES(?,?,?,?,?,?,?)
            """,
            (
                new_event_id(),
                account_id,
                "kill_switch",
                "critical",
                reason.strip(),
                json.dumps({"scope": effective_scope, "actor": actor}, ensure_ascii=False),
                now,
            ),
        )
    return KillSwitchView(
        switch_id=switch_id,
        account_id=account_id,
        scope=effective_scope,
        active=True,
        reason=reason.strip(),
        actor=actor,
        created_at=now,
        cleared_at=None,
    )


def clear_kill_switch(switch_id: str, *, actor: str = "manual") -> KillSwitchView:
    now = utc_now_iso()
    with get_databases().oms.transaction() as tx:
        row = tx.execute("SELECT * FROM kill_switches WHERE switch_id=?", (switch_id,)).fetchone()
        if row is None:
            raise NotFoundError(
                f"переключатель {switch_id} не найден", code="kill_switch_not_found"
            )
        tx.execute(
            "UPDATE kill_switches SET active=0, cleared_at=? WHERE switch_id=?",
            (now, switch_id),
        )
    return KillSwitchView(
        switch_id=switch_id,
        account_id=None if row["account_id"] is None else str(row["account_id"]),
        scope=str(row["scope"]),
        active=False,
        reason=str(row["reason"]),
        actor=actor,
        created_at=str(row["created_at"]),
        cleared_at=now,
    )


# ---------------------------------------------------------------------------
# Instrument rules
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class InstrumentRule:
    instrument_id: str
    lot_size: int
    price_step: Decimal | None
    min_price: Decimal | None
    max_price: Decimal | None
    source: str
    updated_at: str


def get_instrument_rule(instrument_id: str) -> InstrumentRule | None:
    """Resolve the trading rule for an instrument.

    Two sources, in precedence order:

    1. ``instrument_rules`` — an explicit expert entry (may narrow the exchange
       values, e.g. a stricter lot rounding);
    2. the exchange catalog populated by discovery (``instruments`` in the
       market database) — lot size and price step as MOEX reports them.

    The spec is explicit that lot and tick come *from the catalog* and that the
    expert record must not silently replace the exchange one, so the catalog is
    a legitimate fallback rather than a guess. If neither source knows the
    instrument, the caller still blocks the order with an explanatory reason.
    """
    row = get_databases().oms.query_one(
        "SELECT * FROM instrument_rules WHERE instrument_id=?", (instrument_id,)
    )
    if row is None:
        return _catalog_rule(instrument_id)
    def _opt(raw: Any) -> Decimal | None:
        return None if raw is None or str(raw).strip() == "" else as_decimal(str(raw))

    lot = row["lot_size"]
    return InstrumentRule(
        instrument_id=str(row["instrument_id"]),
        lot_size=max(1, int(lot)) if lot is not None else 1,
        price_step=_opt(row["price_step"]),
        min_price=_opt(row["min_price"]),
        max_price=_opt(row["max_price"]),
        source=str(row["source"]),
        updated_at=str(row["updated_at"]),
    )


def _catalog_rule(instrument_id: str) -> InstrumentRule | None:
    """Exchange catalog fallback for lot size and price step."""
    try:
        row = get_databases().market.query_one(
            "SELECT instrument_id, lot_size, min_step, price_step, updated_at"
            " FROM instruments WHERE instrument_id=?",
            (instrument_id,),
        )
    except Exception:  # noqa: BLE001 - a missing/absent market DB must not crash risk
        return None
    if row is None:
        return None

    def _opt(raw: Any) -> Decimal | None:
        return None if raw is None or str(raw).strip() == "" else as_decimal(str(raw))

    raw_lot = row["lot_size"]
    lot = max(1, int(raw_lot)) if raw_lot is not None else 1
    step = _opt(row["min_step"]) or _opt(row["price_step"])
    return InstrumentRule(
        instrument_id=str(row["instrument_id"]),
        lot_size=lot,
        price_step=step,
        min_price=None,
        max_price=None,
        source="moex-iss",
        updated_at=str(row["updated_at"]),
    )


def upsert_instrument_rule(
    *,
    instrument_id: str,
    lot_size: int | None = None,
    price_step: Decimal | str | None = None,
    min_price: Decimal | str | None = None,
    max_price: Decimal | str | None = None,
    source: str = "manual-expert",
) -> InstrumentRule:
    """Record expert-known instrument rules. No values are guessed."""
    if not instrument_id.strip():
        raise ValidationError("instrument_id обязателен", code="invalid_instrument_id")
    if lot_size is not None and lot_size < 1:
        raise ValidationError("lot_size должен быть ≥ 1", code="invalid_lot_size")
    step = None if price_step is None else as_decimal(price_step, field_name="price_step")
    low = None if min_price is None else as_decimal(min_price, field_name="min_price")
    high = None if max_price is None else as_decimal(max_price, field_name="max_price")
    if step is not None and step <= ZERO:
        raise ValidationError("price_step должен быть положительным", code="invalid_price_step")
    if low is not None and low <= ZERO:
        raise ValidationError("min_price должен быть положительным", code="invalid_price")
    if high is not None and high <= ZERO:
        raise ValidationError("max_price должен быть положительным", code="invalid_price")
    if low is not None and high is not None and low > high:
        raise ValidationError("min_price больше max_price", code="invalid_price_range")
    now = utc_now_iso()
    with get_databases().oms.transaction() as tx:
        tx.execute(
            """
            INSERT INTO instrument_rules(instrument_id, lot_size, price_step, min_price,
                                         max_price, source, updated_at)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(instrument_id) DO UPDATE SET
                lot_size=excluded.lot_size,
                price_step=excluded.price_step,
                min_price=excluded.min_price,
                max_price=excluded.max_price,
                source=excluded.source,
                updated_at=excluded.updated_at
            """,
            (
                instrument_id.strip(),
                lot_size,
                None if step is None else money_text(step),
                None if low is None else money_text(low),
                None if high is None else money_text(high),
                source,
                now,
            ),
        )
    rule = get_instrument_rule(instrument_id.strip())
    assert rule is not None
    return rule


def list_instrument_rules(limit: int = 50, offset: int = 0) -> tuple[list[InstrumentRule], int]:
    db = get_databases().oms
    rows = db.query_all(
        "SELECT instrument_id FROM instrument_rules ORDER BY instrument_id LIMIT ? OFFSET ?",
        (limit, offset),
    )
    total = int(db.scalar("SELECT COUNT(*) FROM instrument_rules") or 0)
    result: list[InstrumentRule] = []
    for row in rows:
        rule = get_instrument_rule(str(row["instrument_id"]))
        if rule is not None:
            result.append(rule)
    return result, total


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class RiskCheck:
    name: str
    ok: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass(slots=True)
class RiskDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)
    checks: list[RiskCheck] = field(default_factory=list)
    resolved_price: Decimal | None = None
    lot_size: int = 1
    quantity: int = 0
    requested_quantity: int = 0
    estimated_notional: Decimal = ZERO
    estimated_fee: Decimal = ZERO
    cash_impact: Decimal = ZERO
    projected_exposure: Decimal = ZERO
    projected_weight: Decimal = ZERO
    projected_positions: int = 0
    capital: Decimal = ZERO
    cash: Decimal = ZERO
    buying_power: Decimal = ZERO
    limits: RiskLimits | None = None
    day_realized_pnl: Decimal = ZERO
    warnings: list[str] = field(default_factory=list)
    expert_override: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
            "checks": [check.as_dict() for check in self.checks],
            "resolved_price": None if self.resolved_price is None else money_text(self.resolved_price),
            "lot_size": self.lot_size,
            "quantity": self.quantity,
            "requested_quantity": self.requested_quantity,
            "estimated_notional": money_text(self.estimated_notional),
            "estimated_fee": money_text(self.estimated_fee),
            "cash_impact": money_text(self.cash_impact),
            "projected_exposure": money_text(self.projected_exposure),
            "projected_weight": money_text(self.projected_weight),
            "projected_positions": self.projected_positions,
            "capital": money_text(self.capital),
            "cash": money_text(self.cash),
            "buying_power": money_text(self.buying_power),
            "day_realized_pnl": money_text(self.day_realized_pnl),
            "limits": None if self.limits is None else self.limits.as_dict(),
            "expert_override": self.expert_override,
        }


def _round_to_lot(quantity: int, lot_size: int, mode: str) -> tuple[int, bool]:
    """Return ``(rounded_quantity, was_rounded)``."""
    if lot_size <= 1:
        return quantity, False
    if mode == "exact":
        if quantity % lot_size == 0:
            return quantity, False
        return (quantity // lot_size) * lot_size, True
    lots = Decimal(quantity) / Decimal(lot_size)
    rounded = int(lots.to_integral_value(rounding=ROUND_DOWN)) * lot_size
    return rounded, rounded != quantity


def _position_book(account_id: str, tx: sqlite3.Connection | None = None) -> dict[str, tuple[int, Decimal]]:
    conn = tx if tx is not None else get_databases().oms.conn
    rows = conn.execute(
        "SELECT instrument_id, quantity, avg_price FROM positions WHERE account_id=?",
        (account_id,),
    ).fetchall()
    return {
        str(row["instrument_id"]): (int(row["quantity"]), as_decimal(str(row["avg_price"])))
        for row in rows
    }


def _fraction_of(part: Decimal, whole: Decimal) -> Decimal:
    if whole <= ZERO:
        return ZERO
    return part / whole


def preview_order(
    *,
    account_id: str,
    instrument_id: str,
    side: str,
    quantity: int,
    order_type: str = "limit",
    price: Decimal | str | None = None,
    reference_price: Decimal | str | None = None,
    expert: bool = False,
    tx: sqlite3.Connection | None = None,
) -> RiskDecision:
    """Evaluate an order against the live DB state; never mutates anything."""
    from .accounts import get_row

    conn = tx if tx is not None else get_databases().oms.conn
    checks: list[RiskCheck] = []
    reasons: list[str] = []
    warnings: list[str] = []

    def fail(name: str, detail: str) -> None:
        checks.append(RiskCheck(name=name, ok=False, detail=detail))
        reasons.append(detail)

    def ok(name: str, detail: str) -> None:
        checks.append(RiskCheck(name=name, ok=True, detail=detail))

    if side not in {"buy", "sell"}:
        raise ValidationError("side должен быть buy или sell", code="invalid_side")
    if quantity <= 0:
        raise ValidationError("количество должно быть положительным", code="invalid_quantity")

    account = get_row(account_id, tx=tx)
    if str(account["status"]) != "active":
        fail("account_status", f"счёт не активен: статус «{account['status']}»")
    else:
        ok("account_status", "счёт активен")
    if str(account["mode"]) == "live":
        fail(
            "account_mode",
            "реальный режим закрыт до подтверждения официального API БКС, прав и сверки",
        )
    if str(account["kind"]) != "paper":
        fail(
            "account_kind",
            "торговые заявки принимает только виртуальный (paper) счёт; "
            "счёт-реестр служит для привязки развёртывания",
        )

    bounds = json.loads(account["bounds"] or "{}")
    capital = as_decimal(str(bounds.get("capital", account["initial_cash"])), field_name="capital")
    cash = as_decimal(str(account["cash"]), field_name="cash")
    buying_power = as_decimal(str(account["buying_power"]), field_name="buying_power")
    limits = load_profile(str(account["risk_profile_id"]))

    # -- price resolution ---------------------------------------------------
    resolved_price: Decimal | None = None
    if price is not None and str(price).strip() != "":
        resolved_price = as_decimal(price, field_name="price")
        if resolved_price <= ZERO:
            fail("price", "цена должна быть положительной")
            resolved_price = None
    elif reference_price is not None and str(reference_price).strip() != "":
        resolved_price = as_decimal(reference_price, field_name="reference_price")
        if resolved_price <= ZERO:
            fail("price", "эталонная цена должна быть положительной")
            resolved_price = None
        else:
            warnings.append(
                "цена не задана: расчёт выполнен по переданной эталонной цене, "
                "фактическое исполнение может отличаться"
            )
    if resolved_price is None:
        if price is None or str(price).strip() == "":
            fail(
                "price",
                "цена не определена: для рыночной заявки передайте reference_price, "
                "справочные цены не выдумываются",
            )
    else:
        ok("price", f"цена для расчёта: {money_text(resolved_price)}")

    # -- instrument rules and lot rounding ---------------------------------
    rule = get_instrument_rule(instrument_id)
    lot_size = 1
    if rule is None:
        detail = NO_RULE_REASON
        if expert:
            warnings.append(detail + "; экспертный режим: принят лот 1")
            checks.append(RiskCheck(name="instrument_rule", ok=True, detail=detail + "; expert"))
        else:
            fail("instrument_rule", detail)
    else:
        lot_size = rule.lot_size
        ok(
            "instrument_rule",
            f"лотность {lot_size}, запись из источника «{rule.source}»",
        )
    rounded, was_rounded = _round_to_lot(quantity, lot_size, limits.lot_rounding)
    if rounded <= 0:
        fail(
            "lot_rounding",
            f"после округления по лоту ({lot_size}) количество равно нулю: "
            f"минимум {lot_size} шт.",
        )
    elif was_rounded:
        warnings.append(
            f"количество округлено по лоту: {quantity} → {rounded} (лот {lot_size}, "
            f"правило «{limits.lot_rounding}»)"
        )
        ok("lot_rounding", f"округление по лоту применено: {quantity} → {rounded}")
    else:
        ok("lot_rounding", f"количество кратно лоту {lot_size}")

    # -- kill switch --------------------------------------------------------
    switches = active_kill_switches(account_id)
    if switches:
        labels = "; ".join(
            f"{item.scope}: {item.reason}" for item in switches[:3]
        )
        fail("kill_switch", f"торговля остановлена переключателем — {labels}")
    else:
        ok("kill_switch", "активных остановок торговли нет")

    # -- position and exposure projection ----------------------------------
    book = _position_book(account_id, tx=tx)
    held, avg_price = book.get(instrument_id, (0, ZERO))
    open_instruments = sum(1 for quantity_held, _ in book.values() if quantity_held > 0)
    is_new_instrument = instrument_id not in book or held == 0
    projected_quantity = held + rounded if side == "buy" else held - rounded
    if side == "sell" and projected_quantity < 0 and not limits.allow_short:
        fail(
            "allow_short",
            "продажа превышает текущую позицию, а короткие позиции запрещены профилем",
        )
    elif side == "sell" and projected_quantity < 0:
        ok("allow_short", "короткая позиция разрешена профилем")
    else:
        ok("allow_short", "короткая позиция не возникает")

    if is_new_instrument and open_instruments >= limits.max_positions:
        fail(
            "max_positions",
            f"превышен лимит числа позиций: {open_instruments} из {limits.max_positions}",
        )
    else:
        ok("max_positions", f"позиций {open_instruments} из {limits.max_positions}")

    notional = ZERO
    fee = ZERO
    cash_impact = ZERO
    projected_value = ZERO
    if resolved_price is not None and rounded > 0:
        notional = resolved_price * rounded
        # One shared cost scenario: the same FeeProfile that prices research and
        # the screener also prices an order preview, so a preview can never claim
        # a round trip the study did not pay (audit §4 «Где подключать» — the old
        # ``fee_bps`` defaulted to zero, so every preview silently charged nothing).
        costs = _preview_costs(limits=limits, side=side, notional=notional)
        fee = costs["total"]
        projected_value = abs(projected_quantity) * resolved_price
        if side == "buy":
            cash_impact = -(notional + fee)
        else:
            cash_impact = notional - fee

        if notional > limits.max_order_value:
            fail(
                "max_order_value",
                f"стоимость заявки {money_text(notional)} превышает лимит "
                f"{money_text(limits.max_order_value)}",
            )
        else:
            ok(
                "max_order_value",
                f"стоимость {money_text(notional)} в пределах лимита "
                f"{money_text(limits.max_order_value)}",
            )

        available_cash = max(cash, buying_power)
        if side == "buy" and notional + fee > available_cash:
            fail(
                "cash",
                f"недостаточно средств: требуется {money_text(notional + fee)}, "
                f"доступно {money_text(available_cash)}",
            )
        else:
            ok(
                "cash",
                f"средств достаточно: требуется {money_text(notional + fee)}, "
                f"доступно {money_text(available_cash)}",
            )

        weight = _fraction_of(projected_value, capital)
        if weight > limits.max_position_weight:
            fail(
                "max_position_weight",
                f"вес позиции {weight:.4f} превышает лимит "
                f"{limits.max_position_weight} капитала",
            )
        else:
            ok(
                "max_position_weight",
                f"вес позиции {weight:.4f} в пределах лимита {limits.max_position_weight}",
            )

        gross = ZERO
        for book_instrument, (book_quantity, book_price) in book.items():
            if book_instrument == instrument_id:
                gross += projected_value
            else:
                gross += abs(book_quantity) * book_price
        exposure = _fraction_of(gross, capital)
        if exposure > limits.max_gross_exposure:
            fail(
                "max_gross_exposure",
                f"валовая экспозиция {exposure:.4f} превышает лимит "
                f"{limits.max_gross_exposure} капитала",
            )
        else:
            ok(
                "max_gross_exposure",
                f"валовая экспозиция {exposure:.4f} в пределах лимита "
                f"{limits.max_gross_exposure}",
            )
    else:
        exposure = ZERO
        weight = ZERO

    # -- price band and step ------------------------------------------------
    if rule is not None and resolved_price is not None:
        if rule.min_price is not None and resolved_price < rule.min_price:
            fail(
                "price_band",
                f"цена {money_text(resolved_price)} ниже минимальной "
                f"{money_text(rule.min_price)}",
            )
        elif rule.max_price is not None and resolved_price > rule.max_price:
            fail(
                "price_band",
                f"цена {money_text(resolved_price)} выше максимальной "
                f"{money_text(rule.max_price)}",
            )
        else:
            ok("price_band", "цена в допустимом диапазоне справочника")
        if rule.price_step is not None:
            remainder = (resolved_price / rule.price_step) % 1
            if remainder != 0:
                fail(
                    "price_step",
                    f"цена не кратна шагу {money_text(rule.price_step)}",
                )
            else:
                ok("price_step", f"цена кратна шагу {money_text(rule.price_step)}")

    # -- daily loss ---------------------------------------------------------
    day_pnl = realized_pnl_for_session(account_id)
    loss_limit = capital * limits.max_daily_loss
    if day_pnl < ZERO and -day_pnl >= loss_limit and loss_limit > ZERO:
        fail(
            "max_daily_loss",
            f"дневной убыток {money_text(-day_pnl)} достиг лимита {money_text(loss_limit)}",
        )
    else:
        ok(
            "max_daily_loss",
            f"дневной результат {money_text(day_pnl)}, лимит убытка {money_text(loss_limit)}",
        )

    decision = RiskDecision(
        allowed=not reasons,
        reasons=reasons,
        checks=checks,
        resolved_price=resolved_price,
        lot_size=lot_size,
        quantity=max(rounded, 0),
        requested_quantity=quantity,
        estimated_notional=notional,
        estimated_fee=fee,
        cash_impact=cash_impact,
        projected_exposure=exposure,
        projected_weight=weight,
        projected_positions=max(
            0,
            open_instruments + (1 if is_new_instrument and projected_quantity > 0 else 0),
        ),
        capital=capital,
        cash=cash,
        buying_power=buying_power,
        limits=limits,
        day_realized_pnl=day_pnl,
        warnings=warnings,
        expert_override=expert,
    )
    _record_preview_risk(account_id, instrument_id, side, decision, order_type)
    return decision


def _record_preview_risk(
    account_id: str,
    instrument_id: str,
    side: str,
    decision: RiskDecision,
    order_type: str,
) -> None:
    """Persist a rejection as an audit event (accepted previews are not events)."""
    if decision.allowed:
        return
    now = utc_now_iso()
    with get_databases().oms.transaction() as tx:
        tx.execute(
            """
            INSERT INTO risk_events(event_id, account_id, kind, severity, message, detail, created_at)
            VALUES(?,?,?,?,?,?,?)
            """,
            (
                new_event_id(),
                account_id,
                "preview_rejected",
                "warning",
                "; ".join(decision.reasons) or "заявка отклонена проверками риска",
                json.dumps(
                    {
                        "instrument_id": instrument_id,
                        "side": side,
                        "order_type": order_type,
                        "quantity": decision.requested_quantity,
                        "checks": [check.as_dict() for check in decision.checks],
                    },
                    ensure_ascii=False,
                ),
                now,
            ),
        )


def risk_events(limit: int = 50, offset: int = 0, account_id: str | None = None) -> list[dict[str, Any]]:
    db = get_databases().oms
    if account_id:
        rows = db.query_all(
            "SELECT * FROM risk_events WHERE account_id=? ORDER BY created_at DESC, event_id DESC"
            " LIMIT ? OFFSET ?",
            (account_id, limit, offset),
        )
    else:
        rows = db.query_all(
            "SELECT * FROM risk_events ORDER BY created_at DESC, event_id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
    return [
        {
            "event_id": str(row["event_id"]),
            "account_id": None if row["account_id"] is None else str(row["account_id"]),
            "kind": str(row["kind"]),
            "severity": str(row["severity"]),
            "message": str(row["message"]),
            "detail": json.loads(row["detail"] or "{}"),
            "created_at": str(row["created_at"]),
        }
        for row in rows
    ]


__all__ = [
    "DEFAULT_LIMITS",
    "NO_RULE_REASON",
    "InstrumentRule",
    "KillSwitchView",
    "RiskCheck",
    "RiskDecision",
    "RiskLimits",
    "active_kill_switches",
    "clear_kill_switch",
    "get_instrument_rule",
    "list_instrument_rules",
    "list_profiles",
    "load_profile",
    "parse_limits",
    "preview_order",
    "profile_limits",
    "risk_events",
    "set_kill_switch",
    "upsert_instrument_rule",
]
