"""Accounts, orders, ledger verification, risk switch and instrument rules.

Every path listed in the normative action/API matrix for this router is mounted
here, under both the legacy prefix (``/api/accounts``) and the versioned one
(``/api/v1/accounts``) because the matrix lists both. No path outside the matrix
is defined here, so nothing collides with the portfolio/deployment routers.

Contract notes:

* mutations that create orders require ``Idempotency-Key``;
* a preview must be refreshed whenever any input field changes — the server
  re-validates risk on submit and rejects a stale ``preview_id`` with 409;
* live mode is refused with 403 ``live_disabled``;
* manual fills are expert-only simulation and are marked ``simulated=1``.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import JSONResponse

from ..dto import ApiModel, Money, StrictRequest, UtcDatetime, paginate_params
from ..errors import FieldError, ValidationError
from ..timeutil import to_iso
from ..oms import accounts as accounts_svc
from ..oms import ledger as ledger_svc
from ..oms import orders as orders_svc
from ..oms import outbox as outbox_svc
from ..oms import risk as risk_svc
from ..routers._common import request_id_of, run_idempotent

router = APIRouter(tags=["accounts"])


def _idempotency_key(key: str | None, *, what: str) -> str:
    """Validate ``Idempotency-Key`` locally so a missing header is a clean 422.

    The shared helper raises the same error with plain dicts in
    ``field_errors``; validating here keeps the error envelope strongly typed.
    """
    if key is None or not key.strip():
        raise ValidationError(
            f"Заголовок Idempotency-Key обязателен для {what}",
            code="idempotency_key_required",
            field_errors=[
                FieldError(
                    field="Idempotency-Key",
                    message="заголовок обязателен",
                    code="missing",
                )
            ],
        )
    cleaned = key.strip()
    if len(cleaned) > 200:
        raise ValidationError(
            "Заголовок Idempotency-Key длиннее 200 символов",
            code="idempotency_key_too_long",
            field_errors=[
                FieldError(
                    field="Idempotency-Key",
                    message="не более 200 символов",
                    code="too_long",
                )
            ],
        )
    return cleaned


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


class AccountDto(ApiModel):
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
    registry_kind: str | None = None
    paper_binding: dict[str, Any] | None = None
    created_at: str
    updated_at: str


class AccountListDto(ApiModel):
    items: list[AccountDto]
    next_cursor: str | None = None
    total: int


class AccountCreateRequest(StrictRequest):
    name: str
    kind: str = "paper"
    mode: str = "paper"
    currency: str = "RUB"
    initial_cash: Money = Decimal("0")
    risk_profile_id: str = "default"
    registry_kind: str | None = None
    expert: bool = False


class OrderPreviewRequest(StrictRequest):
    account_id: str
    instrument_id: str
    side: str
    quantity: int
    order_type: str = "limit"
    price: Money | None = None
    reference_price: Money | None = None
    time_in_force: str = "day"
    expert: bool = False


class OrderCreateRequest(StrictRequest):
    account_id: str
    client_order_id: str
    preview_id: str
    instrument_id: str
    side: str
    quantity: int
    order_type: str = "limit"
    price: Money | None = None
    reference_price: Money | None = None
    time_in_force: str = "day"
    expert: bool = False
    deployment_id: str | None = None
    model_id: str | None = None


class OrderDto(ApiModel):
    order_id: str
    client_order_id: str
    account_id: str
    instrument_id: str
    side: str
    order_type: str
    quantity: int
    remaining_quantity: int
    price: str | None = None
    filled_quantity: int
    avg_fill_price: str | None = None
    status: str
    time_in_force: str
    reject_reason: str | None = None
    source: str
    deployment_id: str | None = None
    model_id: str | None = None
    created_at: str
    updated_at: str


class OrderListDto(ApiModel):
    items: list[OrderDto]
    next_cursor: str | None = None
    total: int


class FillRequestDto(StrictRequest):
    expert: bool = False
    quantity: int
    price: Money
    fee: Money = Decimal("0")
    explicit_fee: bool = False
    executed_at: UtcDatetime | None = None
    note: str = ""


class FillDto(ApiModel):
    fill_id: str
    order_id: str
    account_id: str
    instrument_id: str
    side: str
    quantity: int
    price: str
    fee: str
    executed_at: str
    simulated: bool
    ledger_entry_ids: list[str] = []
    realized_pnl: str
    cash_after: str
    order_status: str


class CancelRequest(StrictRequest):
    reason: str = ""


class KillSwitchRequest(StrictRequest):
    account_id: str | None = None
    reason: str
    scope: str | None = None


class KillSwitchDto(ApiModel):
    switch_id: str
    account_id: str | None = None
    scope: str
    active: bool
    reason: str
    actor: str
    created_at: str
    cleared_at: str | None = None


class InstrumentRuleRequest(StrictRequest):
    instrument_id: str
    lot_size: int | None = None
    price_step: Money | None = None
    min_price: Money | None = None
    max_price: Money | None = None
    source: str = "manual-expert"


class InstrumentRuleDto(ApiModel):
    instrument_id: str
    lot_size: int
    price_step: str | None = None
    min_price: str | None = None
    max_price: str | None = None
    source: str
    updated_at: str


class LedgerVerifyDto(ApiModel):
    account_id: str
    ok: bool
    entries_checked: int
    chain_ok: bool
    first_bad_seq: int | None = None
    first_bad_reason: str = ""
    mismatches: int
    cash_from_ledger: str
    cash_recorded: str
    cash_matches: bool
    genesis_checksum: str
    note: str


class PaperBindingRequest(StrictRequest):
    paper_account_id: str


class AccountSummaryDto(ApiModel):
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


class AccountSummaryListDto(ApiModel):
    items: list[AccountSummaryDto]
    currencies: list[str]
    note: str


class RiskProfileDto(ApiModel):
    profile_id: str
    name: str
    version: int
    limits: dict[str, Any]
    created_at: str


def _account_dto(view: accounts_svc.AccountView) -> AccountDto:
    return AccountDto(
        account_id=view.account_id,
        kind=view.kind,
        name=view.name,
        currency=view.currency,
        mode=view.mode,
        status=view.status,
        initial_cash=view.initial_cash,
        cash=view.cash,
        buying_power=view.buying_power,
        risk_profile_id=view.risk_profile_id,
        bounds=view.bounds,
        bcs_link=view.bcs_link,
        live_enabled=view.live_enabled,
        registry_kind=view.registry_kind,
        paper_binding=view.paper_binding,
        created_at=view.created_at,
        updated_at=view.updated_at,
    )


def _order_dto(view: orders_svc.OrderView) -> OrderDto:
    return OrderDto(
        order_id=view.order_id,
        client_order_id=view.client_order_id,
        account_id=view.account_id,
        instrument_id=view.instrument_id,
        side=view.side,
        order_type=view.order_type,
        quantity=view.quantity,
        remaining_quantity=view.remaining_quantity,
        price=view.price,
        filled_quantity=view.filled_quantity,
        avg_fill_price=view.avg_fill_price,
        status=view.status,
        time_in_force=view.time_in_force,
        reject_reason=view.reject_reason,
        source=view.source,
        deployment_id=view.deployment_id,
        model_id=view.model_id,
        created_at=view.created_at,
        updated_at=view.updated_at,
    )


# ---------------------------------------------------------------------------
# /api/accounts — legacy prefix from the normative matrix
# ---------------------------------------------------------------------------


@router.get("/api/accounts", response_model=AccountListDto, summary="Список счетов")
def list_accounts_legacy(
    kind: str | None = Query(default=None),
    mode: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> AccountListDto:
    offset, limit_value = paginate_params(limit, cursor)
    items, total = accounts_svc.list_accounts(
        kind=kind, mode=mode, limit=limit_value, offset=offset
    )
    next_token = str(offset + limit_value) if offset + limit_value < total else None
    return AccountListDto(
        items=[_account_dto(item) for item in items], next_cursor=next_token, total=total
    )


@router.post(
    "/api/accounts",
    status_code=201,
    response_model=AccountDto,
    summary="Создать виртуальный счёт (реальный режим закрыт)",
)
async def create_account_legacy(
    payload: AccountCreateRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    async def _handler() -> tuple[int, dict[str, Any]]:
        view = accounts_svc.create_account(
            name=payload.name,
            kind=payload.kind,
            mode=payload.mode,
            currency=payload.currency,
            initial_cash=payload.initial_cash,
            risk_profile_id=payload.risk_profile_id,
            registry_kind=payload.registry_kind,
            expert=payload.expert,
            actor=f"api:{request_id_of(request)}",
        )
        return 201, json.loads(_account_dto(view).model_dump_json())

    # Account creation is naturally retry-safe (a retry with the same name and
    # capital is still one account per call), so the key is honoured when
    # supplied but not mandated — unlike order submission.
    if idempotency_key is None:
        status, body = await _handler()
        return JSONResponse(status_code=status, content=body)
    return await run_idempotent(
        scope="accounts:create",
        key=_idempotency_key(idempotency_key, what="создания счёта"),
        payload=payload.model_dump(mode="json"),
        handler=_handler,
        what="создание счёта",
    )


@router.get(
    "/api/accounts/{account_id}", response_model=AccountDto, summary="Счёт по идентификатору"
)
def get_account_legacy(account_id: str) -> AccountDto:
    return _account_dto(accounts_svc.get_account(account_id))


@router.get(
    "/api/accounts/{account_id}/orders",
    response_model=OrderListDto,
    summary="Заявки счёта",
)
def list_account_orders_legacy(
    account_id: str,
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> OrderListDto:
    offset, limit_value = paginate_params(limit, cursor)
    items, total = orders_svc.list_orders(
        account_id=account_id, status=status, limit=limit_value, offset=offset
    )
    next_token = str(offset + limit_value) if offset + limit_value < total else None
    return OrderListDto(
        items=[_order_dto(item) for item in items], next_cursor=next_token, total=total
    )


@router.get(
    "/api/accounts/{account_id}/ledger/verify",
    response_model=LedgerVerifyDto,
    summary="Проверить цепочку ledger",
)
def verify_ledger_legacy(account_id: str) -> LedgerVerifyDto:
    return LedgerVerifyDto(**ledger_svc.verify(account_id))


@router.post(
    "/api/accounts/orders/preview",
    summary="Проверить заявку (риск, лотность, экспозиция)",
    responses={200: {"description": "Решение риска и preview_id"}},
)
def preview_order_legacy(payload: OrderPreviewRequest) -> dict[str, Any]:
    result = orders_svc.build_preview(
        account_id=payload.account_id,
        instrument_id=payload.instrument_id,
        side=payload.side,
        quantity=payload.quantity,
        order_type=payload.order_type,
        price=payload.price,
        reference_price=payload.reference_price,
        expert=payload.expert,
        time_in_force=payload.time_in_force,
    )
    return result.as_dict()


@router.post(
    "/api/accounts/orders",
    status_code=201,
    response_model=OrderDto,
    summary="Отправить заявку (Idempotency-Key обязателен)",
)
async def create_order_legacy(
    payload: OrderCreateRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    async def _handler() -> tuple[int, dict[str, Any]]:
        view = orders_svc.create_order(
            orders_svc.CreateOrderRequest(
                account_id=payload.account_id,
                instrument_id=payload.instrument_id,
                side=payload.side,
                quantity=payload.quantity,
                order_type=payload.order_type,
                price=payload.price,
                reference_price=payload.reference_price,
                time_in_force=payload.time_in_force,
                client_order_id=payload.client_order_id,
                preview_id=payload.preview_id,
                expert=payload.expert,
                source="manual",
                deployment_id=payload.deployment_id,
                model_id=payload.model_id,
            )
        )
        return 201, json.loads(_order_dto(view).model_dump_json())

    return await run_idempotent(
        scope=f"orders:submit:{payload.account_id}",
        key=_idempotency_key(idempotency_key, what="отправки заявки"),
        payload=payload.model_dump(mode="json"),
        handler=_handler,
        what="отправка заявки",
    )


@router.post(
    "/api/paper/orders/{order_id}/fills",
    response_model=FillDto,
    summary="Смоделировать исполнение (экспертный режим)",
)
def apply_paper_fill(order_id: str, payload: FillRequestDto) -> FillDto:
    result = orders_svc.apply_fill(
        orders_svc.FillRequest(
            order_id=order_id,
            quantity=payload.quantity,
            price=payload.price,
            fee=payload.fee,
            expert=payload.expert,
            actor="manual-expert",
            explicit_fee=payload.explicit_fee,
            executed_at=None if payload.executed_at is None else to_iso(payload.executed_at),
            simulated=True,
        )
    )
    return FillDto(
        fill_id=result.fill["fill_id"],
        order_id=result.fill["order_id"],
        account_id=result.fill["account_id"],
        instrument_id=result.fill["instrument_id"],
        side=result.fill["side"],
        quantity=result.fill["quantity"],
        price=result.fill["price"],
        fee=result.fill["fee"],
        executed_at=result.fill["executed_at"],
        simulated=True,
        ledger_entry_ids=list(result.fill["ledger_entry_ids"]),
        realized_pnl=result.realized_pnl,
        cash_after=result.cash_after,
        order_status=result.order.status,
    )


@router.post("/api/orders/{order_id}/cancel", response_model=OrderDto, summary="Отменить заявку")
def cancel_order(order_id: str, payload: CancelRequest | None = None) -> OrderDto:
    reason = payload.reason if payload is not None else ""
    return _order_dto(orders_svc.cancel_order(order_id, reason=reason, actor="manual"))


@router.post(
    "/api/risk/kill-switch",
    status_code=201,
    response_model=KillSwitchDto,
    summary="Остановить торговлю по счёту",
)
def engage_kill_switch(payload: KillSwitchRequest) -> KillSwitchDto:
    switch = risk_svc.set_kill_switch(
        account_id=payload.account_id,
        reason=payload.reason,
        actor="manual",
        scope=payload.scope,
    )
    return KillSwitchDto(
        switch_id=switch.switch_id,
        account_id=switch.account_id,
        scope=switch.scope,
        active=switch.active,
        reason=switch.reason,
        actor=switch.actor,
        created_at=switch.created_at,
        cleared_at=switch.cleared_at,
    )


@router.post(
    "/api/instruments/rules",
    status_code=201,
    response_model=InstrumentRuleDto,
    summary="Задать правила инструмента (лотность, шаг цены)",
)
def upsert_instrument_rule(payload: InstrumentRuleRequest) -> InstrumentRuleDto:
    rule = risk_svc.upsert_instrument_rule(
        instrument_id=payload.instrument_id,
        lot_size=payload.lot_size,
        price_step=payload.price_step,
        min_price=payload.min_price,
        max_price=payload.max_price,
        source=payload.source,
    )
    return InstrumentRuleDto(
        instrument_id=rule.instrument_id,
        lot_size=rule.lot_size,
        price_step=None if rule.price_step is None else format(rule.price_step, "f"),
        min_price=None if rule.min_price is None else format(rule.min_price, "f"),
        max_price=None if rule.max_price is None else format(rule.max_price, "f"),
        source=rule.source,
        updated_at=rule.updated_at,
    )


# ---------------------------------------------------------------------------
# /api/v1/accounts — versioned prefix from the normative matrix
# ---------------------------------------------------------------------------


@router.get("/api/v1/accounts", response_model=AccountListDto, summary="Список счетов (v1)")
def list_accounts_v1(
    kind: str | None = Query(default=None),
    mode: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> AccountListDto:
    return list_accounts_legacy(kind=kind, mode=mode, limit=limit, cursor=cursor)


@router.post(
    "/api/v1/accounts",
    status_code=201,
    response_model=AccountDto,
    summary="Создать счёт (paper или registry; live запрещён)",
)
async def create_account_v1(
    payload: AccountCreateRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    return await create_account_legacy(payload, request, idempotency_key)


# NOTE: ``/api/v1/accounts/summary`` is declared before any ``/api/v1/accounts/{id}``
# route so the literal segment always wins over the path parameter.
@router.get(
    "/api/v1/accounts/summary",
    response_model=AccountSummaryListDto,
    summary="Сводка по счетам (раздельно, без смешивания валют)",
)
def accounts_summary(
    account_id: list[str] | None = Query(default=None, description="Повторяемый параметр"),
) -> AccountSummaryListDto:
    items = accounts_svc.summary(account_id)
    currencies = sorted({item.currency for item in items})
    return AccountSummaryListDto(
        items=[
            AccountSummaryDto(
                account_id=item.account_id,
                name=item.name,
                kind=item.kind,
                mode=item.mode,
                currency=item.currency,
                cash=item.cash,
                equity=item.equity,
                positions_value=item.positions_value,
                realized_pnl=item.realized_pnl,
                positions_count=item.positions_count,
                as_of=item.as_of,
            )
            for item in items
        ],
        currencies=currencies,
        note=(
            "Счета показаны раздельно: остатки не суммируются между валютами и режимами. "
            "Оценка позиций — по цене приобретения, рыночные цены не подставляются."
        ),
    )


@router.get(
    "/api/v1/accounts/{account_id}", response_model=AccountDto, summary="Счёт по идентификатору (v1)"
)
def get_account_v1(account_id: str) -> AccountDto:
    return get_account_legacy(account_id)


@router.get(
    "/api/v1/accounts/{account_id}/orders",
    response_model=OrderListDto,
    summary="Заявки счёта (v1)",
)
def list_account_orders_v1(
    account_id: str,
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> OrderListDto:
    return list_account_orders_legacy(
        account_id=account_id, status=status, limit=limit, cursor=cursor
    )


@router.post(
    "/api/v1/accounts/{account_id}/paper-binding",
    response_model=AccountDto,
    summary="Привязать счёт-реестр к виртуальному счёту",
)
def bind_paper_account(account_id: str, payload: PaperBindingRequest) -> AccountDto:
    view = accounts_svc.bind_paper_account(
        account_id, paper_account_id=payload.paper_account_id, actor="manual"
    )
    return _account_dto(view)


# ---------------------------------------------------------------------------
# Risk profiles (read-only helper used by the reference catalogue)
# ---------------------------------------------------------------------------


@router.get(
    "/api/v1/catalog/risk-profiles",
    response_model=list[RiskProfileDto],
    summary="Профили риска",
)
def risk_profiles() -> list[RiskProfileDto]:
    return [RiskProfileDto(**item) for item in risk_svc.list_profiles()]


@router.get("/api/risk/events", summary="Журнал риск-событий")
def risk_events(
    account_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    offset, limit_value = paginate_params(limit, cursor)
    items = risk_svc.risk_events(limit=limit_value, offset=offset, account_id=account_id)
    return {
        "items": items,
        "next_cursor": str(offset + limit_value) if len(items) == limit_value else None,
        "total": None,
        "note": "Журнал только для чтения: риск-события не редактируются.",
    }


# ---------------------------------------------------------------------------
# Outbox endpoints kept next to accounts (worker-facing, never called by the UI)
# ---------------------------------------------------------------------------


class IntentCreateRequest(StrictRequest):
    account_id: str
    client_order_id: str
    instrument_id: str
    side: str
    quantity: int
    order_type: str = "limit"
    price: Money | None = None
    order_id: str | None = None
    deployment_id: str | None = None
    model_id: str | None = None


class ClaimRequest(StrictRequest):
    worker: str
    limit: int = 1


class AckRequest(StrictRequest):
    broker_ref: str
    note: str = ""


class UnknownRequest(StrictRequest):
    reason: str


class IntentCancelRequest(StrictRequest):
    reason: str = ""


class OutboxFillItem(StrictRequest):
    quantity: int
    price: Money
    fee: Money = Decimal("0")
    executed_at: UtcDatetime | None = None


class OutboxFillsRequest(StrictRequest):
    expert: bool = False
    fills: list[OutboxFillItem]


class ReconcileRequest(StrictRequest):
    account_id: str | None = None
    limit: int = 200


class OutboxKillSwitchRequest(StrictRequest):
    account_id: str | None = None
    reason: str


@router.post("/api/v1/outbox/intents", status_code=201, summary="Создать намерение outbox")
def create_intent(payload: IntentCreateRequest) -> dict[str, Any]:
    intent = outbox_svc.create_intent(
        outbox_svc.IntentRequest(
            account_id=payload.account_id,
            client_order_id=payload.client_order_id,
            quantity=payload.quantity,
            side=payload.side,
            instrument_id=payload.instrument_id,
            price=payload.price,
            order_type=payload.order_type,
            order_id=payload.order_id,
            deployment_id=payload.deployment_id,
            model_id=payload.model_id,
        )
    )
    return intent.as_dict()


@router.post("/api/v1/outbox/{account_id}/claim", summary="Забрать намерения воркеру")
def claim_intents(account_id: str, payload: ClaimRequest) -> dict[str, Any]:
    claimed = outbox_svc.claim(account_id, worker=payload.worker, limit=payload.limit)
    return {
        "account_id": account_id,
        "worker": payload.worker,
        "claimed": [item.as_dict() for item in claimed],
        "count": len(claimed),
        "transport": "local-only",
    }


@router.post("/api/v1/outbox/{intent_id}/ack", summary="Подтвердить намерение ссылкой брокера")
def ack_intent(intent_id: str, payload: AckRequest) -> dict[str, Any]:
    return outbox_svc.ack(intent_id, broker_ref=payload.broker_ref, note=payload.note).as_dict()


@router.post("/api/v1/outbox/{intent_id}/unknown", summary="Отметить неопределённый исход")
def unknown_intent(intent_id: str, payload: UnknownRequest) -> dict[str, Any]:
    return outbox_svc.mark_intent_unknown(intent_id, reason=payload.reason).as_dict()


@router.post(
    "/api/v1/outbox/{intent_id}/fills",
    summary="Применить смоделированные исполнения (expert)",
)
def outbox_fills(intent_id: str, payload: OutboxFillsRequest) -> dict[str, Any]:
    return outbox_svc.apply_fills(
        intent_id,
        fills=[
            outbox_svc.FillBatchItem(
                quantity=item.quantity,
                price=item.price,
                fee=item.fee,
                executed_at=None if item.executed_at is None else to_iso(item.executed_at),
            )
            for item in payload.fills
        ],
        expert=payload.expert,
        actor="worker",
    )


@router.post("/api/v1/outbox/{intent_id}/cancel", summary="Отменить намерение")
def cancel_intent(intent_id: str, payload: IntentCancelRequest) -> dict[str, Any]:
    return outbox_svc.cancel_intent(intent_id, reason=payload.reason, actor="worker").as_dict()


@router.post("/api/v1/outbox/reconcile", summary="Сверка outbox с заявками (только отчёт)")
def reconcile_outbox(payload: ReconcileRequest) -> dict[str, Any]:
    return outbox_svc.reconcile(payload.account_id, limit=payload.limit)


@router.post("/api/v1/outbox/kill-switch", summary="Остановка торговли со стороны outbox")
def outbox_kill_switch(payload: OutboxKillSwitchRequest) -> dict[str, Any]:
    return outbox_svc.kill_switch_engage(
        account_id=payload.account_id, reason=payload.reason, actor="manual"
    )


@router.get("/api/v1/outbox/{account_id}/status", summary="Состояние outbox счёта")
def outbox_status(account_id: str) -> dict[str, Any]:
    return outbox_svc.status(account_id)


__all__ = ["router"]
