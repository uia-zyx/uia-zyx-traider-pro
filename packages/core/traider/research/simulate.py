"""Single-instrument simulation: shared by the HTTP route and the job handler.

Scope is deliberately narrow and stated in the result: **one instrument**. A
portfolio simulation needs an allocator, a shared risk budget and a
cross-sectional universe policy; this module does not pretend to have them, and
``scope`` in the payload says so.

Two honesty rules are enforced here rather than in the router:

* a bar whose price is unknown or non-positive is never traded -- the trade is
  skipped and counted, so ``fill_rate`` cannot be inflated by a fabricated fill;
* ``signals`` longer or shorter than the price series is a validation error, not
  a silent truncation.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Sequence

import polars as pl

from ..errors import FieldError, NotFoundError, ValidationError
from ..timeutil import utc_now_iso
from . import backtest as BT
from . import fees as FEES

SIMULATION_IMPL_VERSION = "3"
SIMULATION_SCOPE = "single_instrument"
MAX_RETURNED_TRADES = 2000


@dataclass(slots=True)
class SimulationSpec:
    """Validated inputs for one simulation run."""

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
    fee_profile: Any = None


@dataclass(slots=True)
class SimulationOutcome:
    """Everything the route and the job return about a simulation."""

    instrument_id: str
    dataset: str
    dataset_hash: str
    bars: int
    metrics: dict[str, Any]
    equity: list[dict[str, Any]]
    drawdown: list[dict[str, Any]]
    trades: list[dict[str, Any]]
    skipped: list[dict[str, Any]]
    costs: dict[str, Any]
    warnings: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "dataset": self.dataset,
            "dataset_hash": self.dataset_hash,
            "bars": int(self.bars),
            "metrics": dict(self.metrics),
            "equity": list(self.equity),
            "drawdown": list(self.drawdown),
            "trades": list(self.trades),
            "skipped": list(self.skipped),
            "costs": dict(self.costs),
            "warnings": list(self.warnings),
            "scope": SIMULATION_SCOPE,
            "generated_at": utc_now_iso(),
            "impl_version": SIMULATION_IMPL_VERSION,
        }


def momentum_signals(prices: Sequence[float], *, threshold: float = 0.0) -> list[float]:
    """Causal sign of the previous return; unknown prices produce no signal."""
    signals: list[float] = []
    previous: float | None = None
    for price in prices:
        if previous is None or not (price > 0) or not (previous > 0):
            signals.append(0.0)
        else:
            change = price / previous - 1.0
            signals.append(1.0 if change > threshold else 0.0)
        if price > 0:
            previous = price
    return signals


def _cost_model(spec: SimulationSpec) -> BT.CostModel:
    try:
        capital = Decimal(str(spec.capital))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(
            "некорректный капитал симуляции",
            code="invalid_capital",
            field_errors=[
                FieldError(field="capital", message="ожидается десятичная строка", code="invalid")
            ],
        ) from exc
    if capital <= 0:
        raise ValidationError(
            "капитал симуляции должен быть положительным",
            code="invalid_capital",
            field_errors=[FieldError(field="capital", message="> 0", code="invalid")],
        )
    profile = spec.fee_profile or FEES.symmetric_profile(
        commission_bps=spec.commission_bps, slippage_bps=spec.slippage_bps
    )
    return BT.cost_model_from_profile(
        profile,
        max_participation=float(spec.max_participation),
        initial_cash=capital,
        allow_short=False,
        stop_loss_pct=float(spec.stop_loss_pct),
        take_profit_pct=float(spec.take_profit_pct),
    )


def run_simulation(spec: SimulationSpec) -> SimulationOutcome:
    """Run one single-instrument simulation with explicit costs."""
    instrument_id = (spec.instrument_id or "").strip()
    if not instrument_id:
        raise ValidationError(
            "не указан инструмент",
            code="missing_instrument",
            field_errors=[FieldError(field="instrument_id", message="required", code="required")],
        )
    from .trainer import load_dataset_frame

    frame, dataset_hash, _manifest = load_dataset_frame(spec.dataset)
    selected = frame.filter(pl.col("instrument_id") == instrument_id)
    if selected.height == 0:
        raise NotFoundError(
            f"инструмент {instrument_id} отсутствует в наборе {spec.dataset}",
            code="instrument_not_in_dataset",
            details={
                "instrument_id": instrument_id,
                "manifest_id": spec.dataset,
                "available": sorted(
                    {str(item) for item in frame["instrument_id"].unique().to_list()}
                )[:50],
            },
        )
    ordered = selected.sort("ts")
    if ordered.height < 2:
        raise ValidationError(
            "для симуляции нужно минимум два бара",
            code="insufficient_bars",
            details={"bars": ordered.height},
        )
    prices = [
        float(value) if value is not None and float(value) > 0 else float("nan")
        for value in ordered["close"].to_list()
    ]
    available = [moment is not None for moment in ordered["available_at"].to_list()]
    if spec.signals is not None:
        signals = [float(item) for item in spec.signals]
        if len(signals) != len(prices):
            raise ValidationError(
                "длина signals должна совпадать с числом баров",
                code="signals_length_mismatch",
                field_errors=[
                    FieldError(
                        field="signals",
                        message=f"ожидалось {len(prices)}, получено {len(signals)}",
                        code="invalid",
                    )
                ],
            )
    else:
        signals = momentum_signals(prices, threshold=float(spec.entry_threshold))
    result = BT.simulate_single_instrument(
        instrument_id=instrument_id,
        signals=signals,
        prices=prices,
        available=available,
        costs=_cost_model(spec),
        lot=max(1, int(spec.lot)),
    )
    return SimulationOutcome(
        instrument_id=instrument_id,
        dataset=spec.dataset,
        dataset_hash=dataset_hash,
        bars=ordered.height,
        metrics=dict(result.metrics),
        equity=list(result.equity),
        drawdown=list(result.drawdown),
        trades=[
            {
                "instrument_id": trade.instrument_id,
                "side": trade.side,
                "quantity": int(trade.quantity),
                "price": format(trade.price, "f"),
                "notional": format(trade.notional, "f"),
                "cost": format(trade.cost, "f"),
                "executed_at": str(trade.executed_at),
                "reason": trade.reason,
            }
            for trade in result.trades[:MAX_RETURNED_TRADES]
        ],
        skipped=list(result.skipped),
        costs=dict(result.costs),
        warnings=[
            *result.warnings,
            "Симуляция охватывает один инструмент: портфельные эффекты не моделируются",
        ],
    )


def spec_from_request(request: dict[str, Any]) -> SimulationSpec:
    """Build a spec from a job request payload.

    An explicit ``0`` bps survives: only an absent field falls back to the
    default, so a diagnostic "no costs" run is possible (audit P11).
    """
    profile = FEES.profile_from_payload(request)
    return SimulationSpec(
        instrument_id=str(request.get("instrument_id") or ""),
        dataset=str(request.get("dataset") or request.get("manifest_id") or ""),
        signals=request.get("signals"),
        entry_threshold=_number(request, "entry_threshold", 0.0),
        capital=str(request.get("capital") or "100000"),
        commission_bps=float(profile.buy_bps),
        slippage_bps=float(profile.slippage_buy_bps),
        max_participation=_number(request, "max_participation", 0.10),
        lot=int(request.get("lot") or 1),
        stop_loss_pct=_number(request, "stop_loss_pct", 0.0),
        take_profit_pct=_number(request, "take_profit_pct", 0.0),
        fee_profile=profile,
    )


def _number(payload: dict[str, Any], key: str, default: float) -> float:
    raw = payload.get(key)
    if raw is None:
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def run_simulate_job(ctx: Any) -> dict[str, Any]:
    """Job handler for kind ``simulate``."""
    request = dict(getattr(ctx, "request", {}) or {})
    dataset = str(request.get("dataset") or request.get("manifest_id") or "").strip()
    if not dataset:
        raise ValidationError(
            "не выбран набор данных для симуляции",
            code="no_dataset",
            field_errors=[FieldError(field="dataset", message="required", code="required")],
        )
    ctx.progress(0.1, stage="dataset", message="Чтение набора данных")
    ctx.check_cancelled()
    ctx.progress(0.4, stage="simulate", message="Симуляция")
    outcome = run_simulation(spec_from_request(request))
    ctx.check_cancelled()
    ctx.progress(1.0, stage="done", message="Симуляция завершена")
    return outcome.to_dict()


def register() -> None:
    """Register the ``simulate`` handler (idempotent)."""
    from ..jobs import register_handler

    register_handler("simulate", run_simulate_job)


__all__ = [
    "SIMULATION_IMPL_VERSION",
    "SIMULATION_SCOPE",
    "SimulationOutcome",
    "SimulationSpec",
    "momentum_signals",
    "register",
    "run_simulate_job",
    "run_simulation",
    "spec_from_request",
]
