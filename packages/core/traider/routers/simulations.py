"""Simulation router: one-instrument what-if runs.

``POST /api/simulations`` deliberately supports **a single instrument**. A
multi-instrument simulation needs a portfolio allocator, a shared risk budget and
a cross-sectional universe policy -- none of which this endpoint claims to have.
``GET /api/simulations`` states that scope explicitly rather than implying
portfolio support.

The simulation itself lives in :mod:`traider.research.simulate` so the HTTP route
and the ``simulate`` job handler cannot drift apart.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ..db import get_databases
from ..dto import ApiModel, StrictRequest
from ..research import simulate as SIM

router = APIRouter(prefix="/api/simulations", tags=["simulations"])


class SimulationRequest(StrictRequest):
    instrument_id: str
    dataset: str
    signals: list[float] | None = None
    entry_threshold: float = 0.0
    capital: str = "100000"
    commission_bps: float = 5.0
    slippage_bps: float = 2.0
    max_participation: float = 0.10
    lot: int = 1
    stop_loss_pct: float = 0.0
    take_profit_pct: float = 0.0


class SimulationMetricsDto(ApiModel):
    initial_cash: str
    final_equity: str
    net_pnl: str
    net_pnl_pct: float
    max_drawdown: float
    turnover: float
    trade_count: int
    skipped_count: int
    steps: int
    fill_rate: float


class SimulationTradeDto(ApiModel):
    instrument_id: str
    side: str
    quantity: int
    price: str
    notional: str
    cost: str
    executed_at: str
    reason: str


class SimulationResponse(ApiModel):
    instrument_id: str
    dataset: str
    dataset_hash: str
    bars: int
    metrics: SimulationMetricsDto
    equity: list[dict[str, Any]]
    drawdown: list[dict[str, Any]]
    trades: list[SimulationTradeDto]
    skipped: list[dict[str, Any]]
    costs: dict[str, Any]
    warnings: list[str]
    scope: str
    generated_at: str


@router.post(
    "",
    status_code=201,
    response_model=SimulationResponse,
    summary="Симуляция одного инструмента",
    responses={
        404: {"description": "Набор данных или инструмент не найден"},
        422: {"description": "Некорректные параметры симуляции"},
    },
)
def run_simulation(payload: SimulationRequest) -> JSONResponse:
    """Simulate a long-only single-instrument strategy with explicit costs."""
    outcome = SIM.run_simulation(
        SIM.SimulationSpec(
            instrument_id=payload.instrument_id,
            dataset=payload.dataset,
            signals=payload.signals,
            entry_threshold=float(payload.entry_threshold),
            capital=str(payload.capital),
            commission_bps=float(payload.commission_bps),
            slippage_bps=float(payload.slippage_bps),
            max_participation=float(payload.max_participation),
            lot=int(payload.lot),
            stop_loss_pct=float(payload.stop_loss_pct),
            take_profit_pct=float(payload.take_profit_pct),
        )
    )
    body = SimulationResponse(
        instrument_id=outcome.instrument_id,
        dataset=outcome.dataset,
        dataset_hash=outcome.dataset_hash,
        bars=outcome.bars,
        metrics=SimulationMetricsDto(**_metrics_payload(outcome.metrics)),
        equity=outcome.equity,
        drawdown=outcome.drawdown,
        trades=[SimulationTradeDto(**trade) for trade in outcome.trades],
        skipped=outcome.skipped,
        costs=outcome.costs,
        warnings=outcome.warnings,
        scope=SIM.SIMULATION_SCOPE,
        generated_at=outcome.to_dict()["generated_at"],
    )
    return JSONResponse(status_code=201, content=body.model_dump(mode="json"))


@router.get(
    "",
    response_model=dict[str, Any],
    summary="Возможности симуляции",
)
def simulation_scope() -> dict[str, Any]:
    """State the endpoint's scope honestly instead of implying portfolio support."""
    experiments = int(get_databases().models.scalar("SELECT COUNT(*) FROM experiments") or 0)
    return {
        "scope": SIM.SIMULATION_SCOPE,
        "supported_instruments": 1,
        "multi_instrument": {
            "supported": False,
            "reason": (
                "Портфельная симуляция требует аллокатора, общего риск-бюджета и "
                "кросс-секционной политики вселенной: используйте арену или обучение"
            ),
            "alternatives": ["/api/arena/sessions", "/api/v1/jobs?kind=train_experiment"],
        },
        "execution_model": "next_available_quote",
        "tie_break": "stop_first",
        "experiments_available": experiments,
    }


def _metrics_payload(metrics: dict[str, Any]) -> dict[str, Any]:
    """Narrow the backtest metrics to the DTO, keeping exact decimal strings."""
    return {
        "initial_cash": str(metrics["initial_cash"]),
        "final_equity": str(metrics["final_equity"]),
        "net_pnl": str(metrics["net_pnl"]),
        "net_pnl_pct": float(metrics["net_pnl_pct"]),
        "max_drawdown": float(metrics["max_drawdown"]),
        "turnover": float(metrics["turnover"]),
        "trade_count": int(metrics["trade_count"]),
        "skipped_count": int(metrics["skipped_count"]),
        "steps": int(metrics["steps"]),
        "fill_rate": float(metrics["fill_rate"]),
    }


__all__ = [
    "SimulationRequest",
    "SimulationResponse",
    "router",
]
