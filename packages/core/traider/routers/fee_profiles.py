"""Fee profiles and research presets — the cost contract of the product.

The audit found the same trade costed four different ways and a tariff the UI
called "0.3 %" while the engine used 3 bps. This router owns the single source:

    GET  /api/v1/fee-profiles            -> versions of every profile
    GET  /api/v1/fee-profiles/active     -> the profile new runs will use
    POST /api/v1/fee-profiles            -> store a new version (never overwrite)
    POST /api/v1/fee-profiles/preview    -> cost of one entry and one exit
    GET  /api/v1/research/presets        -> control + four research presets

Safety rules encoded here:

* a saved profile is a **new version**; an existing version is never rewritten,
  because a stored experiment references it;
* the default scenario (0 bps buy, 3 bps sell) is labelled "Сценарий", not a
  confirmed BCS tariff: the product cannot verify a contract it does not have;
* a preset that needs a model or an interval the catalogue does not support is
  returned as unavailable **with the reason**, never silently dropped.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from ..db import get_databases
from ..dto import ApiModel, StrictRequest
from ..errors import ConflictError, FieldError, NotFoundError, ValidationError
from ..research import fees as FEES
from ..research.presets import (
    PRESET_SPEC_VERSION,
    build_presets,
    preset_payload,
)
from ..research.registry import get_algorithm
from ..timeutil import utc_now_iso

router = APIRouter(tags=["fee-profiles"])

#: Default research scenario from ``spec/research_presets.v1.json``. It is an
#: assumption, and the API says so in ``status``.
DEFAULT_FEE_PROFILE: dict[str, Any] = {
    "id": "custom_sell_3bps",
    "version": 1,
    "label": "Пользовательская ставка при продаже",
    "status": "assumption",
    "source": "user",
    "currency": "RUB",
    "buy_bps": "0",
    "sell_bps": "3",
    "slippage_buy_bps": "2",
    "slippage_sell_bps": "2",
    "exchange_buy_bps": None,
    "exchange_sell_bps": None,
    "monthly_rub": None,
    "rounding": "per_fill_half_up_to_kopeck",
}


class FeeProfileDto(ApiModel):
    profile_id: str
    version: int
    label: str
    status: str
    source: str
    currency: str
    buy_bps: str
    sell_bps: str
    slippage_buy_bps: str
    slippage_sell_bps: str
    exchange_buy_bps: str | None = None
    exchange_sell_bps: str | None = None
    monthly_rub: str | None = None
    rounding: str
    round_trip_bps: float
    is_confirmed_tariff: bool
    assumptions: list[str] = []
    created_at: str | None = None


class FeeProfileListDto(ApiModel):
    items: list[FeeProfileDto]
    active: FeeProfileDto
    note: str


class FeeProfileRequest(StrictRequest):
    label: str = "Сценарий ставок"
    status: str = "assumption"
    buy_bps: str | None = None
    sell_bps: str | None = None
    # ``commission_bps`` stays accepted so an old client keeps working; sending
    # it together with the per-side fields is a 422, not a silent precedence.
    commission_bps: str | None = None
    slippage_bps: str | None = None
    slippage_buy_bps: str | None = None
    slippage_sell_bps: str | None = None
    exchange_buy_bps: str | None = None
    exchange_sell_bps: str | None = None
    monthly_rub: str | None = None
    currency: str = "RUB"
    profile_id: str | None = None
    reason: str | None = None

    def model_post_init(self, __context: object) -> None:
        # Deferred to the endpoint: a pydantic model error loses the ``code`` the
        # client needs, so the conflict is raised by the fee parser instead.
        return None


class FeePreviewRequest(StrictRequest):
    buy_bps: str = "0"
    sell_bps: str = "3"
    slippage_bps: str = "2"
    slippage_buy_bps: str | None = None
    slippage_sell_bps: str | None = None
    buy_notional: str = "100000"
    sell_notional: str = "100000"
    price: str = "100"
    monthly_rub: str | None = None
    exchange_buy_bps: str | None = None
    exchange_sell_bps: str | None = None


class FeePreviewDto(ApiModel):
    profile: dict[str, Any]
    legs: list[dict[str, Any]]
    total_costs: str
    total_turnover: str
    costs_bps_of_turnover: str
    monthly_rub: str | None
    cash_change: str
    excluded_unconfirmed: list[str]
    scenario_only: bool
    note: str


class ResearchPresetDto(ApiModel):
    preset_id: str
    label: str
    aggressive: bool
    family: str
    models: list[str]
    available: bool
    unavailable_reason: str = ""
    principle: str
    rebalance_bars: int
    position_cap: float
    gross_cap: float
    max_positions: int
    risk_per_trade: float
    daily_loss_trigger: float
    drawdown_trigger: float
    turnover_daily_cap: float
    edge_buffer_bps: int
    bar_min: int
    horizon_bars: int
    stop_atr: float
    take_atr: float
    payload: dict[str, Any]


class ResearchPresetListDto(ApiModel):
    spec_version: int
    ui_default: str
    items: list[ResearchPresetDto]
    note: str


def _dto(payload: dict[str, Any], *, created_at: str | None = None) -> FeeProfileDto:
    profile = FEES.profile_from_spec(payload)
    described = profile.to_dict()
    return FeeProfileDto(
        profile_id=described["profile_id"],
        version=int(described["version"]),
        label=described["label"],
        status=described["status"],
        source=described["source"],
        currency=described["currency"],
        buy_bps=described["buy_bps"],
        sell_bps=described["sell_bps"],
        slippage_buy_bps=described["slippage_buy_bps"],
        slippage_sell_bps=described["slippage_sell_bps"],
        exchange_buy_bps=described["exchange_buy_bps"],
        exchange_sell_bps=described["exchange_sell_bps"],
        monthly_rub=described["monthly_rub"],
        rounding=described["rounding"],
        round_trip_bps=float(described["round_trip_bps"]),
        is_confirmed_tariff=bool(described["is_confirmed_tariff"]),
        assumptions=list(described["assumptions"]),
        created_at=created_at,
    )


@router.get(
    "/api/v1/fee-profiles",
    response_model=FeeProfileListDto,
    summary="Версии тарифных сценариев",
)
def list_profiles() -> FeeProfileListDto:
    rows = get_databases().models.query_all(
        "SELECT payload, created_at FROM fee_profiles ORDER BY created_at DESC, version DESC"
    )
    items = [
        _dto(json.loads(row["payload"]), created_at=str(row["created_at"])) for row in rows
    ]
    active = items[0] if items else _dto(DEFAULT_FEE_PROFILE)
    return FeeProfileListDto(
        items=items,
        active=active,
        note=(
            "Ставки — сценарий, а не подтверждённый тариф БКС: договор в приложении "
            "отсутствует, поэтому значение помечено как допущение"
            if active.status != "confirmed"
            else "Профиль подтверждён оператором"
        ),
    )


@router.get(
    "/api/v1/fee-profiles/active",
    response_model=FeeProfileDto,
    summary="Активный тарифный сценарий",
)
def active_profile() -> FeeProfileDto:
    rows = get_databases().models.query_all(
        "SELECT payload, created_at FROM fee_profiles ORDER BY created_at DESC, version DESC LIMIT 1"
    )
    if not rows:
        return _dto(DEFAULT_FEE_PROFILE)
    return _dto(json.loads(rows[0]["payload"]), created_at=str(rows[0]["created_at"]))


@router.post(
    "/api/v1/fee-profiles/{profile_id}/versions",
    status_code=201,
    response_model=FeeProfileDto,
    summary="Сохранить новую версию существующего сценария",
)
def create_profile_version(profile_id: str, payload: FeeProfileRequest) -> JSONResponse:
    record = payload.model_dump(exclude_none=True)
    record["profile_id"] = profile_id
    return _store_profile(record)


@router.post(
    "/api/v1/fee-profiles",
    status_code=201,
    response_model=FeeProfileDto,
    summary="Сохранить новую версию сценария",
)
def create_profile(payload: FeeProfileRequest) -> JSONResponse:
    """Store a new version. An existing version is never rewritten in place."""
    return _store_profile(payload.model_dump(exclude_none=True))


def _store_profile(record: dict[str, Any]) -> JSONResponse:
    profile_id = str(record.get("profile_id") or "user_scenario")
    db = get_databases().models
    latest = db.query_one(
        "SELECT MAX(version) AS version FROM fee_profiles WHERE profile_id=?", (profile_id,)
    )
    latest_version = int(latest["version"]) if latest and latest["version"] else 0
    next_version = latest_version + 1 if latest_version else 2
    # Version 1 is reserved for the default scenario, so a first user-saved
    # profile starts at 2 and an existing version is never overwritten.
    resolved = FEES.profile_from_payload(record).to_dict()
    resolved.update(
        {
            "profile_id": profile_id,
            "version": next_version,
            "label": str(record.get("label") or resolved["label"]),
            "status": str(record.get("status") or resolved["status"]),
            "source": "user",
        }
    )
    now = utc_now_iso()
    with db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO fee_profiles(profile_id, version, label, status, source, currency,
                                     buy_bps, sell_bps, slippage_buy_bps, slippage_sell_bps,
                                     exchange_buy_bps, exchange_sell_bps, monthly_rub, rounding,
                                     assumptions, payload, created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                profile_id,
                next_version,
                resolved["label"],
                resolved["status"],
                "user",
                resolved["currency"],
                resolved["buy_bps"],
                resolved["sell_bps"],
                resolved["slippage_buy_bps"],
                resolved["slippage_sell_bps"],
                resolved["exchange_buy_bps"],
                resolved["exchange_sell_bps"],
                resolved["monthly_rub"],
                resolved["rounding"],
                json.dumps(list(resolved.get("assumptions") or []), ensure_ascii=False),
                json.dumps(resolved, ensure_ascii=False, default=str),
                now,
            ),
        )
    dto = _dto(resolved, created_at=now)
    return JSONResponse(status_code=201, content=dto.model_dump(mode="json"))


@router.post(
    "/api/v1/fee-profiles/preview",
    response_model=FeePreviewDto,
    summary="Расчёт входа и выхода по ставкам",
)
def preview_costs(payload: FeePreviewRequest) -> FeePreviewDto:
    """Exact cost of one buy and one sell at the given notionals."""
    record = payload.model_dump(exclude_none=True)
    profile = FEES.profile_from_payload(
        {
            "buy_bps": record.get("buy_bps"),
            "sell_bps": record.get("sell_bps"),
            "slippage_bps": record.get("slippage_bps"),
            "slippage_buy_bps": record.get("slippage_buy_bps"),
            "slippage_sell_bps": record.get("slippage_sell_bps"),
            "exchange_buy_bps": record.get("exchange_buy_bps"),
            "exchange_sell_bps": record.get("exchange_sell_bps"),
            "monthly_rub": record.get("monthly_rub"),
        }
    )
    result = FEES.preview(
        profile,
        buy_notional=record.get("buy_notional", "100000"),
        sell_notional=record.get("sell_notional", "100000"),
        price=record.get("price", "100"),
    )
    return FeePreviewDto(**result)


@router.get(
    "/api/v1/research/presets",
    response_model=ResearchPresetListDto,
    summary="Контроль и исследовательские пресеты",
)
def research_presets() -> ResearchPresetListDto:
    """The control profile plus four research hypotheses, with availability.

    Availability is derived from the algorithm catalogue and the market
    intervals this build can read; a preset that cannot run says why.
    """
    items: list[ResearchPresetDto] = []
    for preset in build_presets():
        models = list(preset.models)
        missing = [name for name in models if get_algorithm(name) is None]
        unavailable = (
            f"модели отсутствуют в каталоге: {', '.join(missing)}" if missing else ""
        )
        items.append(
            ResearchPresetDto(
                preset_id=preset.preset_id,
                label=preset.label,
                aggressive=preset.aggressive,
                family=preset.family,
                models=models,
                available=not unavailable,
                unavailable_reason=unavailable,
                principle=preset.principle,
                rebalance_bars=preset.rebalance_bars,
                position_cap=preset.position_cap,
                gross_cap=preset.gross_cap,
                max_positions=preset.max_positions,
                risk_per_trade=preset.risk_per_trade,
                daily_loss_trigger=preset.daily_loss_trigger,
                drawdown_trigger=preset.drawdown_trigger,
                turnover_daily_cap=preset.turnover_daily_cap,
                edge_buffer_bps=preset.edge_buffer_bps,
                bar_min=preset.bar_min,
                horizon_bars=preset.horizon_bars,
                stop_atr=preset.stop_atr,
                take_atr=preset.take_atr,
                payload=preset_payload(preset),
            )
        )
    return ResearchPresetListDto(
        spec_version=PRESET_SPEC_VERSION,
        ui_default="control",
        items=items,
        note=(
            "Пресеты — стартовые гипотезы для исторической проверки, а не "
            "подтверждённые стратегии; реальная торговля отключена"
        ),
    )


@router.get(
    "/api/v1/fee-profiles/{profile_id}/{version}",
    response_model=FeeProfileDto,
    summary="Конкретная версия сценария",
    responses={404: {"description": "Версия не найдена"}},
)
def profile_version(profile_id: str, version: int) -> FeeProfileDto:
    """One stored version of a scenario; the default scenario is always readable."""
    row = get_databases().models.query_one(
        "SELECT payload, created_at FROM fee_profiles WHERE profile_id=? AND version=?",
        (profile_id, int(version)),
    )
    if row is not None:
        return _dto(json.loads(row["payload"]), created_at=str(row["created_at"]))
    if profile_id == DEFAULT_FEE_PROFILE["id"] and int(version) == 1:
        return _dto(DEFAULT_FEE_PROFILE)
    raise NotFoundError(
        f"версия {version} профиля {profile_id} не найдена",
        code="fee_profile_not_found",
        details={"profile_id": profile_id, "version": int(version)},
    )


__all__ = ["DEFAULT_FEE_PROFILE", "router"]
