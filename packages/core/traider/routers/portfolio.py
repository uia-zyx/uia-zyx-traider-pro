"""Portfolio router: ledger page, positions and read-only reconciliation report.

The reconcile endpoint **reports** discrepancies and never repairs them. An
automatic fix would destroy the audit trail, so every finding carries the exact
manual next step instead.
"""

from __future__ import annotations

from fastapi import APIRouter, Query

from ..dto import ApiModel, paginate_params
from ..db import get_databases
from ..oms import accounts as accounts_svc
from ..oms import ledger as ledger_svc
from ..oms import risk as risk_svc
from ..timeutil import utc_now_iso

router = APIRouter(tags=["portfolio"])


class LedgerEntryDto(ApiModel):
    entry_id: str
    account_id: str
    seq: int
    entry_type: str
    instrument_id: str | None = None
    amount: str
    quantity: int
    balance_after: str
    reference_id: str | None = None
    created_at: str
    checksum: str


class LedgerListDto(ApiModel):
    items: list[LedgerEntryDto]
    next_cursor: str | None = None
    total: int
    note: str


class PositionDto(ApiModel):
    instrument_id: str
    quantity: int
    avg_price: str
    book_value: str
    realized_pnl: str
    updated_at: str


class PositionListDto(ApiModel):
    account_id: str
    items: list[PositionDto]
    book_value_total: str
    note: str


class ReconcileFinding(ApiModel):
    check: str
    ok: bool
    severity: str
    detail: str
    manual_action: str


class ReconcileReportDto(ApiModel):
    account_id: str
    ok: bool
    as_of: str
    findings: list[ReconcileFinding]
    cash_recorded: str
    cash_from_ledger: str
    positions_book_value: str
    equity_book: str
    unapplied_intents: int
    report_only: bool
    note: str


def _ledger_dto(entry: dict[str, object]) -> LedgerEntryDto:
    return LedgerEntryDto(
        entry_id=str(entry["entry_id"]),
        account_id=str(entry["account_id"]),
        seq=int(str(entry["seq"])),
        entry_type=str(entry["entry_type"]),
        instrument_id=None if entry["instrument_id"] is None else str(entry["instrument_id"]),
        amount=str(entry["amount"]),
        quantity=int(str(entry["quantity"])),
        balance_after=str(entry["balance_after"]),
        reference_id=None if entry["reference_id"] is None else str(entry["reference_id"]),
        created_at=str(entry["created_at"]),
        checksum=str(entry["checksum"]),
    )


@router.get(
    "/api/accounts/{account_id}/ledger",
    response_model=LedgerListDto,
    summary="Проводки счёта (журнал только на добавление)",
)
def account_ledger(
    account_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> LedgerListDto:
    offset, limit_value = paginate_params(limit, cursor)
    items, total = ledger_svc.entries(account_id, limit=limit_value, offset=offset)
    next_token = str(offset + limit_value) if offset + limit_value < total else None
    return LedgerListDto(
        items=[_ledger_dto(item) for item in items],
        next_cursor=next_token,
        total=total,
        note=(
            "Журнал append-only: строки не изменяются и не удаляются. "
            "Исправление оформляется новой проводкой типа adjustment."
        ),
    )


@router.get(
    "/api/accounts/{account_id}/positions",
    response_model=PositionListDto,
    summary="Позиции счёта по цене приобретения",
)
def account_positions(account_id: str) -> PositionListDto:
    items = accounts_svc.positions(account_id)
    total = sum((ledger_svc.as_decimal(item["book_value"]) for item in items), ledger_svc.ZERO)
    return PositionListDto(
        account_id=account_id,
        items=[
            PositionDto(
                instrument_id=str(item["instrument_id"]),
                quantity=int(str(item["quantity"])),
                avg_price=str(item["avg_price"]),
                book_value=str(item["book_value"]),
                realized_pnl=str(item["realized_pnl"]),
                updated_at=str(item["updated_at"]),
            )
            for item in items
        ],
        book_value_total=ledger_svc.money_text(total),
        note=(
            "Оценка по цене приобретения: рыночные цены не выдумываются. "
            "Для рыночной оценки сохраните снимок с явно переданными marks."
        ),
    )


@router.get(
    "/api/accounts/{account_id}/reconcile",
    response_model=ReconcileReportDto,
    summary="Сверка счёта (только отчёт, без автоисправлений)",
)
def reconcile_account(account_id: str) -> ReconcileReportDto:
    account = accounts_svc.get_row(account_id)
    verification = ledger_svc.verify(account_id)
    positions = accounts_svc.positions(account_id)
    book_value = sum(
        (ledger_svc.as_decimal(item["book_value"]) for item in positions), ledger_svc.ZERO
    )
    cash = ledger_svc.as_decimal(str(account["cash"]))
    db = get_databases().oms
    unapplied = int(
        db.scalar(
            "SELECT COUNT(*) FROM outbox_intents WHERE account_id=? AND status IN"
            " ('pending','claimed','unknown')",
            (account_id,),
        )
        or 0
    )
    unknown_intents = int(
        db.scalar(
            "SELECT COUNT(*) FROM outbox_intents WHERE account_id=? AND status='unknown'",
            (account_id,),
        )
        or 0
    )
    switches = risk_svc.active_kill_switches(account_id)

    chain_ok = bool(verification["chain_ok"])
    cash_ok = bool(verification["cash_matches"])
    findings: list[ReconcileFinding] = [
        ReconcileFinding(
            check="ledger_chain",
            ok=chain_ok,
            severity="info" if chain_ok else "critical",
            detail=(
                "цепочка контрольных сумм сходится"
                if chain_ok
                else f"первое расхождение в seq={verification['first_bad_seq']}: "
                f"{verification['first_bad_reason']}"
            ),
            manual_action=(
                "действий не требуется"
                if chain_ok
                else "остановить торговлю по счёту и разобрать журнал вручную: "
                "автоматическое исправление запрещено"
            ),
        ),
        ReconcileFinding(
            check="cash_balance",
            ok=cash_ok,
            severity="info" if cash_ok else "critical",
            detail=(
                f"баланс {verification['cash_recorded']} совпадает с суммой проводок"
                if cash_ok
                else f"баланс {verification['cash_recorded']} не совпадает с проводками "
                f"{verification['cash_from_ledger']}"
            ),
            manual_action=(
                "действий не требуется"
                if cash_ok
                else "проверить последние операции и оформить корректирующую проводку "
                "с обоснованием"
            ),
        ),
        ReconcileFinding(
            check="negative_cash",
            ok=cash >= ledger_svc.ZERO,
            severity="info" if cash >= ledger_svc.ZERO else "warning",
            detail=f"денежный остаток {ledger_svc.money_text(cash)}",
            manual_action=(
                "действий не требуется"
                if cash >= ledger_svc.ZERO
                else "проверить капитал и комиссии: отрицательный остаток недопустим"
            ),
        ),
        ReconcileFinding(
            check="positions_non_negative",
            ok=all(int(item["quantity"]) >= 0 for item in positions),
            severity="warning",
            detail=f"позиций: {len(positions)}",
            manual_action="короткие позиции не поддерживаются: проверить журнал исполнений",
        ),
        ReconcileFinding(
            check="outbox_unapplied",
            ok=unapplied == 0,
            severity="info" if unapplied == 0 else "warning",
            detail=f"намерений без подтверждения: {unapplied} (из них unknown: {unknown_intents})",
            manual_action=(
                "действий не требуется"
                if unapplied == 0
                else "выполнить сверку outbox и принять решение по каждому unknown вручную"
            ),
        ),
    ]
    if switches:
        findings.append(
            ReconcileFinding(
                check="kill_switch",
                ok=False,
                severity="info",
                detail="торговля остановлена: " + "; ".join(item.reason for item in switches[:3]),
                manual_action="снять остановку только после разбора причин",
            )
        )
    else:
        findings.append(
            ReconcileFinding(
                check="kill_switch",
                ok=True,
                severity="info",
                detail="активных остановок торговли нет",
                manual_action="действий не требуется",
            )
        )
    return ReconcileReportDto(
        account_id=account_id,
        ok=all(finding.ok for finding in findings),
        as_of=utc_now_iso(),
        findings=findings,
        cash_recorded=str(verification["cash_recorded"]),
        cash_from_ledger=str(verification["cash_from_ledger"]),
        positions_book_value=ledger_svc.money_text(book_value),
        equity_book=ledger_svc.money_text(cash + book_value),
        unapplied_intents=unapplied,
        report_only=True,
        note=(
            "Это отчёт, а не исправление: расхождения не устраняются автоматически. "
            "Каждая находка содержит ручное действие."
        ),
    )


__all__ = ["router"]
