"""Append-only ledger with a checksum chain per account.

Invariants (auditable through :func:`verify`):

* ``seq`` is dense and monotonic per account (1, 2, 3, ...);
* every row stores a checksum chained to its predecessor, so mutating an
  existing row is detectable even when the mutation keeps types valid;
* rows are never updated or deleted — a correction is a new ``adjustment`` row
  with a mandatory reference (expert audit trail);
* ``balance_after`` is the account cash after the entry;
* ``cash == initial_cash + Σ cash deltas``. ``realized_pnl`` rows are *memo*
  entries that do not move cash: the cash side of a sale is already recorded
  by ``trade_sell`` (notional) and ``fee`` (commission), so counting the PnL
  again would double-count. Memo rows only carry PnL attribution.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from ..db import Database, get_databases
from ..errors import NotFoundError, ValidationError
from ..ids import entry_id as new_entry_id
from ..timeutil import session_date_to_utc, to_iso, utc_now, utc_to_session_date

ZERO: Final[Decimal] = Decimal("0")
KOPECK: Final[Decimal] = Decimal("0.01")
POSITION_PRICE_QUANT: Final[Decimal] = Decimal("0.000001")

ENTRY_TYPES: Final[tuple[str, ...]] = (
    "deposit",
    "fee",
    "trade_buy",
    "trade_sell",
    "realized_pnl",
    "adjustment",
)

#: Memo entries: informational, no cash movement.
MEMO_ENTRY_TYPES: Final[frozenset[str]] = frozenset({"realized_pnl"})

GENESIS_CHECKSUM: Final[str] = hashlib.sha256(b"traider-pro/ledger/genesis/v1").hexdigest()


def as_decimal(value: Decimal | str | int, *, field_name: str = "amount") -> Decimal:
    """Parse an exact decimal, rejecting floats and non-finite values."""
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, bool):
        raise ValidationError(
            f"{field_name}: boolean is not a decimal amount",
            code="invalid_amount",
            field_errors=[
                {"field": field_name, "message": "boolean is not a decimal", "code": "invalid"}
            ],  # type: ignore[list-item]
        )
    else:
        try:
            parsed = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValidationError(
                f"{field_name}: ожидается точная десятичная строка",
                code="invalid_amount",
            ) from exc
    if not parsed.is_finite():
        raise ValidationError(f"{field_name}: значение должно быть конечным", code="invalid_amount")
    return parsed


def money_text(value: Decimal) -> str:
    """Canonical storage form: plain decimal string, never exponent notation."""
    return format(value, "f")


@contextlib.contextmanager
def use_tx(db: Database, tx: sqlite3.Connection | None = None) -> Iterator[sqlite3.Connection]:
    """Reuse an open transaction, or open one for this call."""
    if tx is not None:
        yield tx
        return
    with db.transaction() as connection:
        yield connection


def _checksum_of(row: dict[str, Any], prev_checksum: str) -> str:
    payload = {
        "prev": prev_checksum,
        "entry_id": row["entry_id"],
        "account_id": row["account_id"],
        "seq": int(row["seq"]),
        "entry_type": row["entry_type"],
        "instrument_id": row["instrument_id"] or "",
        "amount": row["amount"],
        "quantity": int(row["quantity"]),
        "balance_after": row["balance_after"],
        "reference_id": row["reference_id"] or "",
        "created_at": row["created_at"],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _row_entry(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "entry_id": str(row["entry_id"]),
        "account_id": str(row["account_id"]),
        "seq": int(row["seq"]),
        "entry_type": str(row["entry_type"]),
        "instrument_id": row["instrument_id"],
        "amount": str(row["amount"]),
        "quantity": int(row["quantity"]),
        "balance_after": str(row["balance_after"]),
        "reference_id": row["reference_id"],
        "created_at": str(row["created_at"]),
        "checksum": str(row["checksum"]),
    }


def append_entry(
    *,
    account_id: str,
    entry_type: str,
    amount: Decimal | str | int = ZERO,
    quantity: int = 0,
    instrument_id: str | None = None,
    reference_id: str | None = None,
    created_at: str | None = None,
    tx: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Append one immutable ledger row and move the account cash balance."""
    if entry_type not in ENTRY_TYPES:
        raise ValidationError(
            f"неизвестный тип проводки: {entry_type}",
            code="invalid_entry_type",
        )
    amount_value = as_decimal(amount, field_name="amount")
    if entry_type == "adjustment" and not (reference_id or "").strip():
        raise ValidationError(
            "корректировка требует ссылки-обоснования (reference_id)",
            code="adjustment_reference_required",
        )
    is_memo = entry_type in MEMO_ENTRY_TYPES
    cash_delta = ZERO if is_memo else amount_value
    db = get_databases().oms
    timestamp = created_at or utc_now_iso()

    with use_tx(db, tx) as conn:
        account = conn.execute(
            "SELECT cash FROM accounts WHERE account_id=?", (account_id,)
        ).fetchone()
        if account is None:
            raise NotFoundError(f"счёт {account_id} не найден", code="account_not_found")
        previous = conn.execute(
            "SELECT seq, checksum FROM ledger_entries WHERE account_id=? ORDER BY seq DESC LIMIT 1",
            (account_id,),
        ).fetchone()
        seq = 1 if previous is None else int(previous["seq"]) + 1
        prev_checksum = GENESIS_CHECKSUM if previous is None else str(previous["checksum"])

        balance_before = as_decimal(str(account["cash"]), field_name="cash")
        balance_after = balance_before + cash_delta
        conn.execute(
            "UPDATE accounts SET cash=?, updated_at=? WHERE account_id=?",
            (money_text(balance_after), timestamp, account_id),
        )

        row: dict[str, Any] = {
            "entry_id": new_entry_id(),
            "account_id": account_id,
            "seq": seq,
            "entry_type": entry_type,
            "instrument_id": instrument_id,
            "amount": money_text(amount_value),
            "quantity": int(quantity),
            "balance_after": money_text(balance_after),
            "reference_id": reference_id,
            "created_at": timestamp,
        }
        row["checksum"] = _checksum_of(row, prev_checksum)
        conn.execute(
            """
            INSERT INTO ledger_entries(entry_id, account_id, seq, entry_type, instrument_id,
                                       amount, quantity, balance_after, reference_id,
                                       created_at, checksum)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                row["entry_id"],
                row["account_id"],
                row["seq"],
                row["entry_type"],
                row["instrument_id"],
                row["amount"],
                row["quantity"],
                row["balance_after"],
                row["reference_id"],
                row["created_at"],
                row["checksum"],
            ),
        )
        return dict(row)


@dataclass(slots=True)
class TradeApplication:
    """Outcome of booking one fill against the ledger and positions."""

    realized_pnl: Decimal = ZERO
    cash_after: Decimal = ZERO
    position_quantity: int = 0
    position_avg_price: Decimal = ZERO
    entry_ids: list[str] = field(default_factory=list)


def apply_trade(
    *,
    account_id: str,
    instrument_id: str,
    side: str,
    quantity: int,
    price: Decimal,
    fee: Decimal,
    reference_id: str,
    created_at: str | None = None,
    tx: sqlite3.Connection | None = None,
) -> TradeApplication:
    """Book a simulated fill: cash, fee, position and realized PnL.

    Selling opens no short position: a sale larger than the current holding is
    rejected here as a last line of defence (the risk module rejects it first).
    """
    if side not in {"buy", "sell"}:
        raise ValidationError("side должен быть buy или sell", code="invalid_side")
    if quantity <= 0:
        raise ValidationError("количество должно быть положительным", code="invalid_quantity")
    price_value = as_decimal(price, field_name="price")
    fee_value = as_decimal(fee, field_name="fee")
    if price_value <= ZERO:
        raise ValidationError("цена должна быть положительной", code="invalid_price")
    timestamp = created_at or utc_now_iso()

    db = get_databases().oms
    with use_tx(db, tx) as conn:
        position = conn.execute(
            "SELECT quantity, avg_price, realized_pnl FROM positions WHERE account_id=? AND instrument_id=?",
            (account_id, instrument_id),
        ).fetchone()
        held = 0 if position is None else int(position["quantity"])
        avg_price = ZERO if position is None else as_decimal(str(position["avg_price"]))
        realized_total = ZERO if position is None else as_decimal(str(position["realized_pnl"]))

        notional = price_value * quantity
        result = TradeApplication()
        if side == "buy":
            new_quantity = held + quantity
            new_avg = ((avg_price * held) + notional) / new_quantity
            new_avg = new_avg.quantize(POSITION_PRICE_QUANT)
            entry_type, amount, signed_qty = "trade_buy", -notional, quantity
            realized = ZERO
        else:
            if quantity > held:
                raise ValidationError(
                    "продажа превышает текущую позицию: короткие позиции не поддерживаются",
                    code="short_not_allowed",
                )
            new_quantity = held - quantity
            new_avg = avg_price if new_quantity > 0 else ZERO
            entry_type, amount, signed_qty = "trade_sell", notional, -quantity
            realized = ((price_value - avg_price) * quantity - fee_value).quantize(KOPECK)
            realized_total += realized
            result.realized_pnl = realized

        trade_entry = append_entry(
            account_id=account_id,
            entry_type=entry_type,
            amount=amount,
            quantity=signed_qty,
            instrument_id=instrument_id,
            reference_id=reference_id,
            created_at=timestamp,
            tx=conn,
        )
        result.entry_ids.append(trade_entry["entry_id"])
        if fee_value != ZERO:
            fee_entry = append_entry(
                account_id=account_id,
                entry_type="fee",
                amount=-fee_value,
                instrument_id=instrument_id,
                reference_id=reference_id,
                created_at=timestamp,
                tx=conn,
            )
            result.entry_ids.append(fee_entry["entry_id"])
        elif side == "sell":
            # PnL attribution is recorded even when the paper fee is zero.
            pass
        if side == "sell":
            pnl_entry = append_entry(
                account_id=account_id,
                entry_type="realized_pnl",
                amount=realized,
                quantity=quantity,
                instrument_id=instrument_id,
                reference_id=reference_id,
                created_at=timestamp,
                tx=conn,
            )
            result.entry_ids.append(pnl_entry["entry_id"])

        conn.execute(
            """
            INSERT INTO positions(account_id, instrument_id, quantity, avg_price, realized_pnl, updated_at)
            VALUES(?,?,?,?,?,?)
            ON CONFLICT(account_id, instrument_id) DO UPDATE SET
                quantity=excluded.quantity,
                avg_price=excluded.avg_price,
                realized_pnl=excluded.realized_pnl,
                updated_at=excluded.updated_at
            """,
            (
                account_id,
                instrument_id,
                new_quantity,
                money_text(new_avg),
                money_text(realized_total.quantize(KOPECK)),
                timestamp,
            ),
        )
        cash_row = conn.execute(
            "SELECT cash FROM accounts WHERE account_id=?", (account_id,)
        ).fetchone()
        result.cash_after = as_decimal(str(cash_row["cash"]))
        result.position_quantity = new_quantity
        result.position_avg_price = new_avg
        return result


def entries(
    account_id: str, *, limit: int = 50, offset: int = 0
) -> tuple[list[dict[str, Any]], int]:
    """Page of ledger rows, newest first, with a stable ORDER BY."""
    db = get_databases().oms
    if db.query_one("SELECT 1 FROM accounts WHERE account_id=?", (account_id,)) is None:
        raise NotFoundError(f"счёт {account_id} не найден", code="account_not_found")
    rows = db.query_all(
        "SELECT * FROM ledger_entries WHERE account_id=? ORDER BY seq DESC LIMIT ? OFFSET ?",
        (account_id, limit, offset),
    )
    total = int(
        db.scalar("SELECT COUNT(*) FROM ledger_entries WHERE account_id=?", (account_id,)) or 0
    )
    return [_row_entry(row) for row in rows], total


def verify(account_id: str) -> dict[str, Any]:
    """Recompute the checksum chain and report the first mismatching seq."""
    db = get_databases().oms
    account = db.query_one(
        "SELECT initial_cash, cash FROM accounts WHERE account_id=?", (account_id,)
    )
    if account is None:
        raise NotFoundError(f"счёт {account_id} не найден", code="account_not_found")
    rows = db.query_all(
        "SELECT * FROM ledger_entries WHERE account_id=? ORDER BY seq ASC", (account_id,)
    )
    previous_stored = GENESIS_CHECKSUM
    expected_seq = 1
    first_bad_seq: int | None = None
    first_bad_reason = ""
    mismatches = 0
    cash_from_ledger = as_decimal(str(account["initial_cash"]), field_name="initial_cash")
    for row in rows:
        record = _row_entry(row)
        recomputed = _checksum_of(record, previous_stored)
        if first_bad_seq is None:
            if int(record["seq"]) != expected_seq:
                first_bad_seq = expected_seq
                first_bad_reason = (
                    f"нарушена непрерывность seq: ожидался {expected_seq}, найден {record['seq']}"
                )
                mismatches += 1
            elif recomputed != record["checksum"]:
                first_bad_seq = record["seq"]
                first_bad_reason = "контрольная сумма проводки не совпадает с пересчитанной"
                mismatches += 1
        expected_seq = int(record["seq"]) + 1
        previous_stored = record["checksum"]
        if record["entry_type"] not in MEMO_ENTRY_TYPES:
            cash_from_ledger += as_decimal(record["amount"], field_name="amount")

    cash_actual = as_decimal(str(account["cash"]), field_name="cash")
    cash_matches = cash_from_ledger == cash_actual
    ok = first_bad_seq is None and cash_matches
    if first_bad_seq is None and not cash_matches:
        first_bad_reason = "баланс счёта не совпадает с суммой проводок"
    return {
        "account_id": account_id,
        "ok": ok,
        "entries_checked": len(rows),
        "chain_ok": first_bad_seq is None,
        "first_bad_seq": first_bad_seq,
        "first_bad_reason": first_bad_reason,
        "mismatches": mismatches,
        "cash_from_ledger": money_text(cash_from_ledger),
        "cash_recorded": money_text(cash_actual),
        "cash_matches": cash_matches,
        "genesis_checksum": GENESIS_CHECKSUM,
        "note": (
            "Проверка пересчитывает цепочку контрольных сумм и баланс. "
            "Расхождение не исправляется автоматически."
        ),
    }


def session_day_bounds(day: date | None = None) -> tuple[str, str]:
    """UTC bounds of one MOEX session day (Europe/Moscow)."""
    session_day = day or utc_to_session_date(utc_now())
    start = session_date_to_utc(session_day)
    end = session_date_to_utc(session_day + timedelta(days=1))
    return str(to_iso(start)), str(to_iso(end))


def realized_pnl_for_session(account_id: str, day: date | None = None) -> Decimal:
    """Sum of realized PnL memo entries inside one MOEX session day."""
    start_iso, end_iso = session_day_bounds(day)
    rows = get_databases().oms.query_all(
        """
        SELECT amount FROM ledger_entries
        WHERE account_id=? AND entry_type='realized_pnl' AND created_at>=? AND created_at<?
        """,
        (account_id, start_iso, end_iso),
    )
    total = ZERO
    for row in rows:
        total += as_decimal(str(row["amount"]), field_name="amount")
    return total


__all__ = [
    "ENTRY_TYPES",
    "GENESIS_CHECKSUM",
    "MEMO_ENTRY_TYPES",
    "ZERO",
    "TradeApplication",
    "append_entry",
    "apply_trade",
    "as_decimal",
    "entries",
    "money_text",
    "realized_pnl_for_session",
    "session_day_bounds",
    "use_tx",
    "verify",
]
