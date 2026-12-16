"""Virtual accounts, capital and portfolio snapshots.

Two kinds exist and they are *not* interchangeable (spec §"Счета" and
§"Deployments"):

* ``paper`` — a virtual trading account owning cash, ledger, orders, positions;
* ``registry`` — a deployment-side record of a broker account. It never holds
  cash or fills; it can be explicitly bound to a paper account so that a
  deployment is attributable.

Modes are ``paper``, ``replay`` and ``live``. ``live`` is rejected here with
``403 live_disabled``: the real mode stays closed until the official BCS API,
permissions and reconciliation are confirmed. Nothing in this module can create
a real account, and no account is ever created implicitly.

Money is exact: ``decimal.Decimal`` in Python, plain decimal strings in TEXT.
``buying_power`` is cash capped by the gross-exposure headroom of the risk
profile, using book cost (``avg_price``) because the OMS holds no mark prices.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

from ..db import get_databases
from ..errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from ..ids import account_id as new_account_id
from ..ids import snapshot_id as new_snapshot_id
from ..timeutil import utc_now_iso
from .ledger import ZERO, as_decimal, money_text, use_tx

ACCOUNT_KINDS: Final[tuple[str, ...]] = ("paper", "registry")
ACCOUNT_MODES: Final[tuple[str, ...]] = ("paper", "replay", "live")

LIVE_DISABLED_MESSAGE: Final[str] = (
    "Реальный режим закрыт. Он недоступен, пока не подтверждены официальный API БКС, "
    "права доступа и сверка исполнения. Виртуальный и replay-режимы полностью доступны."
)


@dataclass(slots=True)
class AccountView:
    """Plain, already-serialisable account projection."""

    account_id: str
    kind: str
    name: str
    currency: str
    mode: str
    status: str
    initial_cash: str
    cash: str
    buying_power: str
    risk_profile_id: str
    bounds: dict[str, Any]
    bcs_link: dict[str, Any]
    live_enabled: bool
    registry_kind: str | None
    paper_binding: dict[str, Any] | None
    created_at: str
    updated_at: str


def _load_json(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return default
    return parsed if isinstance(parsed, type(default)) else default


def view_of(row: sqlite3.Row | dict[str, Any]) -> AccountView:
    binding_raw = row["paper_binding"]
    return AccountView(
        account_id=str(row["account_id"]),
        kind=str(row["kind"]),
        name=str(row["name"]),
        currency=str(row["currency"]),
        mode=str(row["mode"]),
        status=str(row["status"]),
        initial_cash=str(row["initial_cash"]),
        cash=str(row["cash"]),
        buying_power=str(row["buying_power"]),
        risk_profile_id=str(row["risk_profile_id"]),
        bounds=_load_json(row["bounds"], {}),
        bcs_link=_load_json(row["bcs_link"], {}),
        live_enabled=bool(row["live_enabled"]),
        registry_kind=None if row["registry_kind"] is None else str(row["registry_kind"]),
        paper_binding=None if not binding_raw else _load_json(binding_raw, {}),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def get_row(account_id: str, *, tx: sqlite3.Connection | None = None) -> sqlite3.Row:
    db = get_databases().oms
    conn = tx if tx is not None else db.conn
    row = conn.execute("SELECT * FROM accounts WHERE account_id=?", (account_id,)).fetchone()
    if row is None:
        raise NotFoundError(f"счёт {account_id} не найден", code="account_not_found")
    return row


def get_account(account_id: str) -> AccountView:
    return view_of(get_row(account_id))


def row_by_client(account_id: str) -> sqlite3.Row:
    return get_row(account_id)


def list_accounts(
    *,
    kind: str | None = None,
    mode: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[AccountView], int]:
    """Stable ordering: newest first, ``account_id`` as the tie-breaker."""
    db = get_databases().oms
    clauses: list[str] = []
    params: list[Any] = []
    if kind:
        if kind not in ACCOUNT_KINDS:
            raise ValidationError(
                "kind должен быть paper или registry",
                code="invalid_account_kind",
            )
        clauses.append("kind=?")
        params.append(kind)
    if mode:
        if mode not in ACCOUNT_MODES:
            raise ValidationError(
                "mode должен быть paper, replay или live",
                code="invalid_account_mode",
            )
        clauses.append("mode=?")
        params.append(mode)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.query_all(
        f"SELECT * FROM accounts{where} ORDER BY created_at DESC, account_id DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    total = int(db.scalar(f"SELECT COUNT(*) FROM accounts{where}", tuple(params)) or 0)
    return [view_of(row) for row in rows], total


def _gross_cost(account_id: str, tx: sqlite3.Connection) -> Decimal:
    rows = tx.execute(
        "SELECT quantity, avg_price FROM positions WHERE account_id=?", (account_id,)
    ).fetchall()
    total = ZERO
    for row in rows:
        total += abs(as_decimal(str(row["avg_price"])) * int(row["quantity"]))
    return total


def compute_buying_power(
    *,
    cash: Decimal,
    capital: Decimal,
    gross_cost: Decimal,
    max_gross_exposure: Decimal,
) -> Decimal:
    """Cash capped by gross-exposure headroom; never negative."""
    if cash <= ZERO:
        return ZERO
    if max_gross_exposure <= ZERO:
        return ZERO
    headroom = capital * max_gross_exposure - gross_cost
    if headroom <= ZERO:
        return ZERO
    return min(cash, headroom)


def refresh_buying_power(
    account_id: str,
    *,
    max_gross_exposure: Decimal,
    tx: sqlite3.Connection | None = None,
    timestamp: str | None = None,
) -> Decimal:
    """Recompute and persist ``buying_power`` inside the caller's transaction."""
    db = get_databases().oms
    with use_tx(db, tx) as conn:
        row = get_row(account_id, tx=conn)
        bounds = _load_json(row["bounds"], {})
        capital = as_decimal(str(bounds.get("capital", row["initial_cash"])), field_name="capital")
        cash = as_decimal(str(row["cash"]), field_name="cash")
        power = compute_buying_power(
            cash=cash,
            capital=capital,
            gross_cost=_gross_cost(account_id, conn),
            max_gross_exposure=max_gross_exposure,
        )
        conn.execute(
            "UPDATE accounts SET buying_power=?, updated_at=? WHERE account_id=?",
            (money_text(power), timestamp or utc_now_iso(), account_id),
        )
        return power


def reject_live(mode: str) -> None:
    """Single gate for real-mode requests, used by every entry point."""
    if mode == "live":
        raise ForbiddenError(LIVE_DISABLED_MESSAGE, code="live_disabled")


def create_account(
    *,
    name: str,
    kind: str = "paper",
    mode: str = "paper",
    currency: str = "RUB",
    initial_cash: Decimal | str | int = "0",
    risk_profile_id: str = "default",
    registry_kind: str | None = None,
    expert: bool = False,
    actor: str = "manual",
) -> AccountView:
    """Create a virtual account. Live mode is refused, not silently downgraded."""
    from .risk import profile_limits

    if kind not in ACCOUNT_KINDS:
        raise ValidationError("kind должен быть paper или registry", code="invalid_account_kind")
    if mode not in ACCOUNT_MODES:
        raise ValidationError(
            "mode должен быть paper, replay или live", code="invalid_account_mode"
        )
    reject_live(mode)
    if not name.strip():
        raise ValidationError("название счёта обязательно", code="invalid_account_name")

    capital = as_decimal(initial_cash, field_name="initial_cash")
    if capital < ZERO:
        raise ValidationError("капитал не может быть отрицательным", code="invalid_capital")

    limits = profile_limits(risk_profile_id)
    exposure_limit = as_decimal(limits["max_gross_exposure"], field_name="max_gross_exposure")
    if kind == "registry":
        if not registry_kind:
            registry_kind = "bcs"
        if registry_kind != "bcs":
            raise ValidationError(
                "для счёта-реестра поддерживается только registry_kind='bcs' (БКС)",
                code="registry_kind_not_allowed",
            )
    if kind == "registry" and capital != ZERO:
        raise ValidationError(
            "счёт-реестр не хранит капитал: капитал ведётся на виртуальном счёте, "
            "к которому он привязан",
            code="registry_capital_not_allowed",
        )

    identifier = new_account_id()
    now = utc_now_iso()
    bounds = {
        "capital": money_text(capital),
        "expert": bool(expert),
        "actor": actor,
        "live_reason": LIVE_DISABLED_MESSAGE,
    }
    buying_power = compute_buying_power(
        cash=capital, capital=capital, gross_cost=ZERO, max_gross_exposure=exposure_limit
    )
    db = get_databases().oms
    with db.transaction() as tx:
        existing = tx.execute(
            "SELECT account_id FROM accounts WHERE kind=? LIMIT 1", (kind,)
        ).fetchone()
        if existing is not None:
            if kind == "paper":
                raise ConflictError(
                    "Виртуальный счёт уже существует: допускается только один paper-счёт. "
                    "Используйте существующий счёт.",
                    code="paper_account_exists",
                )
            raise ConflictError(
                "Счёт БКС уже существует: допускается только один registry-счёт. "
                "Используйте существующий счёт.",
                code="registry_account_exists",
            )
        tx.execute(
            """
            INSERT INTO accounts(account_id, kind, name, currency, mode, status, initial_cash,
                                 cash, buying_power, risk_profile_id, bounds, bcs_link,
                                 live_enabled, registry_kind, paper_binding, created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                identifier,
                kind,
                name.strip(),
                currency.strip().upper() or "RUB",
                mode,
                "active",
                money_text(capital),
                money_text(capital),
                money_text(buying_power),
                risk_profile_id,
                json.dumps(bounds, ensure_ascii=False),
                json.dumps({}, ensure_ascii=False),
                0,
                registry_kind,
                None,
                now,
                now,
            ),
        )
        # ``initial_cash`` *is* the genesis balance of the checksum chain
        # (``ledger.verify`` starts from it), so founding capital must not also
        # be booked as a deposit entry — that would count it twice.
    view = get_account(identifier)
    if kind == "paper" and capital > ZERO:
        write_snapshot(identifier, detail={"reason": "account_created"})
    return view


def account_is_expert(account_id: str) -> bool:
    row = get_row(account_id)
    return bool(_load_json(row["bounds"], {}).get("expert", False))


def bind_paper_account(
    registry_account_id: str, *, paper_account_id: str, actor: str = "manual"
) -> AccountView:
    """Bind a registry account to a paper OMS account (deployment attribution)."""
    db = get_databases().oms
    now = utc_now_iso()
    with db.transaction() as tx:
        registry = get_row(registry_account_id, tx=tx)
        if str(registry["kind"]) != "registry":
            raise ValidationError(
                "привязка выполняется только для счёта-реестра",
                code="not_registry_account",
            )
        paper = get_row(paper_account_id, tx=tx)
        if str(paper["kind"]) != "paper":
            raise ValidationError(
                "привязывать можно только к виртуальному (paper) счёту",
                code="not_paper_account",
            )
        if str(paper["mode"]) == "live":
            reject_live(str(paper["mode"]))
        binding = {
            "paper_account_id": paper_account_id,
            "paper_mode": str(paper["mode"]),
            "paper_currency": str(paper["currency"]),
            "bound_at": now,
            "actor": actor,
            "live_confirmed": False,
        }
        tx.execute(
            "UPDATE accounts SET paper_binding=?, updated_at=? WHERE account_id=?",
            (json.dumps(binding, ensure_ascii=False), now, registry_account_id),
        )
    return get_account(registry_account_id)


def write_snapshot(
    account_id: str,
    *,
    as_of: str | None = None,
    marks: dict[str, Decimal | str] | None = None,
    detail: dict[str, Any] | None = None,
    tx: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Write one ``portfolio_snapshots`` row.

    Without mark prices the position value is book cost, and the snapshot says
    so (``detail.pricing == "book_cost"``) instead of pretending to be a mark.
    """
    db = get_databases().oms
    timestamp = as_of or utc_now_iso()
    with use_tx(db, tx) as conn:
        row = get_row(account_id, tx=conn)
        cash = as_decimal(str(row["cash"]), field_name="cash")
        position_rows = conn.execute(
            "SELECT instrument_id, quantity, avg_price, realized_pnl FROM positions"
            " WHERE account_id=? ORDER BY instrument_id",
            (account_id,),
        ).fetchall()
        positions_value = ZERO
        priced: list[dict[str, Any]] = []
        used_marks = bool(marks)
        for position in position_rows:
            instrument = str(position["instrument_id"])
            quantity = int(position["quantity"])
            avg_price = as_decimal(str(position["avg_price"]))
            if marks and instrument in marks:
                price = as_decimal(marks[instrument], field_name=f"marks.{instrument}")
                price_source = "mark"
            else:
                price = avg_price
                price_source = "book_cost"
                used_marks = used_marks and False
            value = price * quantity
            positions_value += value
            priced.append(
                {
                    "instrument_id": instrument,
                    "quantity": quantity,
                    "avg_price": money_text(avg_price),
                    "price": money_text(price),
                    "price_source": price_source,
                    "value": money_text(value),
                    "realized_pnl": str(position["realized_pnl"]),
                }
            )
        equity = cash + positions_value
        snapshot = new_snapshot_id()
        payload = {
            "pricing": "mark" if used_marks and marks else "book_cost",
            "positions": priced,
            "positions_count": len(priced),
            **(detail or {}),
        }
        conn.execute(
            """
            INSERT INTO portfolio_snapshots(snapshot_id, account_id, as_of, cash, equity,
                                            positions_value, detail)
            VALUES(?,?,?,?,?,?,?)
            """,
            (
                snapshot,
                account_id,
                timestamp,
                money_text(cash),
                money_text(equity),
                money_text(positions_value),
                json.dumps(payload, ensure_ascii=False),
            ),
        )
        return {
            "snapshot_id": snapshot,
            "account_id": account_id,
            "as_of": timestamp,
            "cash": money_text(cash),
            "equity": money_text(equity),
            "positions_value": money_text(positions_value),
            "detail": payload,
        }


def latest_snapshot(account_id: str) -> dict[str, Any] | None:
    get_row(account_id)
    row = get_databases().oms.query_one(
        "SELECT * FROM portfolio_snapshots WHERE account_id=? ORDER BY as_of DESC, snapshot_id DESC LIMIT 1",
        (account_id,),
    )
    if row is None:
        return None
    return {
        "snapshot_id": str(row["snapshot_id"]),
        "account_id": str(row["account_id"]),
        "as_of": str(row["as_of"]),
        "cash": str(row["cash"]),
        "equity": str(row["equity"]),
        "positions_value": str(row["positions_value"]),
        "detail": _load_json(row["detail"], {}),
    }


def positions(account_id: str) -> list[dict[str, Any]]:
    """Current positions with book value; no invented marks."""
    get_row(account_id)
    rows = get_databases().oms.query_all(
        "SELECT * FROM positions WHERE account_id=? ORDER BY instrument_id", (account_id,)
    )
    result: list[dict[str, Any]] = []
    for row in rows:
        quantity = int(row["quantity"])
        avg_price = as_decimal(str(row["avg_price"]))
        result.append(
            {
                "instrument_id": str(row["instrument_id"]),
                "quantity": quantity,
                "avg_price": money_text(avg_price),
                "book_value": money_text(avg_price * quantity),
                "realized_pnl": str(row["realized_pnl"]),
                "updated_at": str(row["updated_at"]),
            }
        )
    return result


@dataclass(slots=True)
class AccountSummary:
    account_id: str
    name: str
    kind: str
    mode: str
    currency: str
    cash: str
    equity: str
    positions_value: str
    realized_pnl: str
    positions_count: int
    as_of: str


def summary(account_ids: list[str] | None = None) -> list[AccountSummary]:
    """Per-account balances. Accounts are kept separate and never totalled
    silently across currencies or modes."""
    db = get_databases().oms
    rows = db.query_all(
        "SELECT * FROM accounts ORDER BY created_at DESC, account_id DESC"
    )
    selected = set(account_ids or [])
    if selected:
        missing = selected - {str(row["account_id"]) for row in rows}
        if missing:
            raise NotFoundError(
                f"счета не найдены: {', '.join(sorted(missing))}",
                code="account_not_found",
            )
        rows = [row for row in rows if str(row["account_id"]) in selected]
    result: list[AccountSummary] = []
    for row in rows:
        identifier = str(row["account_id"])
        cash = as_decimal(str(row["cash"]))
        position_rows = db.query_all(
            "SELECT quantity, avg_price, realized_pnl FROM positions WHERE account_id=?",
            (identifier,),
        )
        positions_value = ZERO
        realized = ZERO
        for position in position_rows:
            positions_value += as_decimal(str(position["avg_price"])) * int(position["quantity"])
            realized += as_decimal(str(position["realized_pnl"]))
        result.append(
            AccountSummary(
                account_id=identifier,
                name=str(row["name"]),
                kind=str(row["kind"]),
                mode=str(row["mode"]),
                currency=str(row["currency"]),
                cash=money_text(cash),
                equity=money_text(cash + positions_value),
                positions_value=money_text(positions_value),
                realized_pnl=money_text(realized),
                positions_count=len(position_rows),
                as_of=utc_now_iso(),
            )
        )
    return result


__all__ = [
    "ACCOUNT_KINDS",
    "ACCOUNT_MODES",
    "LIVE_DISABLED_MESSAGE",
    "AccountSummary",
    "AccountView",
    "account_is_expert",
    "bind_paper_account",
    "compute_buying_power",
    "create_account",
    "get_account",
    "get_row",
    "latest_snapshot",
    "list_accounts",
    "positions",
    "refresh_buying_power",
    "reject_live",
    "row_by_client",
    "summary",
    "view_of",
    "write_snapshot",
]
