"""Shared execution model for backtests, replay and RL.

Every algorithm the trainer compares — Ridge, GBDT, PPO/SAC/TD3 and the
cash/equal benchmarks — goes through :func:`simulate_portfolio`, and that
function is a thin loop over :class:`traider.research.execution.ExecutionState`.
There is therefore one implementation of lots, cash, fees and fills, not two
that can drift apart.

Execution rules (deliberately conservative, all reported in the result):

* a decision made on bar ``t`` is executable no earlier than the quote of bar
  ``t + latency`` (default one step), so a signal computed from a closing price
  can never be filled at that same price;
* commission and slippage are charged in basis points on the traded notional;
* a position is only opened when a real price is present — no price, no trade;
* orders are whole lots; cash is exact and cannot go negative;
* the liquidity cap limits participation to ``max_participation`` of bar volume
  and leaves the remainder as an explicit partial fill;
* when a stop and a take-profit would both trigger inside one bar, the **stop**
  wins (the pessimistic tie-break).

Money is :class:`decimal.Decimal` end to end; floats are used only for the
model's own arrays.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable, Sequence

import numpy as np

from .trading_rules import TradingRules, TradingGate
from .execution import (
    EXECUTION_IMPL_VERSION,
    CENT,
    ZERO,
    CostModel,
    ExecutionState,
    Fill,
    OrderIntent,
    _money,
    _price,
    cost_model_from_profile,
)

BACKTEST_IMPL_VERSION = "5"

_CENT = CENT


@dataclass(slots=True)
class Trade:
    """Deprecated view of :class:`execution.Fill`, kept for old imports."""

    instrument_id: str
    side: str
    quantity: int
    price: Decimal
    notional: Decimal
    cost: Decimal
    executed_at: Any
    reason: str

    @classmethod
    def from_fill(cls, fill: Fill) -> Trade:
        return cls(
            instrument_id=fill.instrument_id,
            side=fill.side,
            quantity=fill.quantity,
            price=fill.price,
            notional=fill.notional,
            cost=fill.cost,
            executed_at=fill.executed_at,
            reason=fill.reason,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "side": self.side,
            "quantity": int(self.quantity),
            "price": format(self.price, "f"),
            "notional": format(self.notional, "f"),
            "cost": format(self.cost, "f"),
            "executed_at": str(self.executed_at),
            "reason": self.reason,
        }


@dataclass(slots=True)
class BacktestResult:
    equity: list[dict[str, Any]] = field(default_factory=list)
    drawdown: list[dict[str, Any]] = field(default_factory=list)
    trades: list[Fill] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    costs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "equity": self.equity,
            "drawdown": self.drawdown,
            "trades": [trade.to_dict() for trade in self.trades],
            "metrics": self.metrics,
            "skipped": self.skipped,
            "warnings": self.warnings,
            "costs": self.costs,
        }


def compute_drawdown(equity: Sequence[float]) -> list[dict[str, Any]]:
    """Peak-to-trough drawdown series (fraction of the running peak)."""
    series: list[dict[str, Any]] = []
    peak = 0.0
    for index, value in enumerate(equity):
        peak = max(peak, value)
        drawdown = 0.0 if peak <= 0 else (value - peak) / peak
        series.append(
            {
                "step": index,
                "equity": round(float(value), 6),
                "drawdown": round(float(drawdown), 6),
            }
        )
    return series


def max_drawdown(equity: Sequence[float]) -> float:
    if not equity:
        return 0.0
    peak = float(equity[0])
    worst = 0.0
    for value in equity:
        peak = max(peak, float(value))
        if peak > 0:
            worst = min(worst, (float(value) - peak) / peak)
    return float(worst)


def _resolve_tie(stop_hit: bool, take_hit: bool) -> str | None:
    """Conservative tie-break: the stop wins when both trigger in one bar."""
    if stop_hit:
        return "stop_loss"
    if take_hit:
        return "take_profit"
    return None


def _quote(matrix: np.ndarray, usable: np.ndarray, step: int, index: int) -> Decimal | None:
    value = matrix[step, index]
    if not usable[step, index] or not np.isfinite(value) or value <= 0:
        return None
    return _price(float(value))


def simulate_portfolio(
    panels: dict[str, Any],
    targets: np.ndarray,
    *,
    prices: np.ndarray,
    available: np.ndarray,
    decision_mask: np.ndarray,
    instrument_ids: Sequence[str],
    lots: Sequence[int] | None = None,
    costs: CostModel | None = None,
    universe_by_step: dict[int, tuple[str, ...]] | None = None,
    volumes: np.ndarray | None = None,
    rules: TradingRules | None = None,
    sessions: np.ndarray | None = None,
) -> BacktestResult:
    """Simulate long-only target weights across a multi-instrument panel.

    Parameters
    ----------
    targets:
        ``(n_steps, n_instruments)`` target weights produced by a model. They
        are lot-rounded and cash-capped by the execution state, never trusted
        as final quantities.
    prices:
        ``(n_steps, n_instruments)`` quote per bar.
    available:
        ``(n_steps, n_instruments)`` boolean, ``True`` when the market had
        published the quote at that step.
    decision_mask:
        ``(n_steps,)`` boolean, ``True`` where the model is allowed to decide.
    volumes:
        Optional ``(n_steps, n_instruments)`` bar volume for the participation
        cap. Absent volume means "no cap known", not "zero liquidity".
    """
    model_costs = costs or CostModel()
    matrix_prices = np.asarray(prices, dtype=np.float64)
    matrix_available = np.asarray(available, dtype=bool)
    weights = np.asarray(targets, dtype=np.float64)
    mask = np.asarray(decision_mask, dtype=bool)
    if matrix_prices.ndim != 2 or weights.ndim != 2:
        raise ValueError("prices and targets must be 2-D (steps x instruments)")
    if matrix_prices.shape != weights.shape:
        raise ValueError("prices and targets must have the same shape")
    instrument_list = [str(item) for item in instrument_ids]
    if len(instrument_list) != matrix_prices.shape[1]:
        raise ValueError("instrument_ids length must match the panel width")
    if matrix_available.shape != matrix_prices.shape:
        raise ValueError("available must have the same shape as prices")
    if mask.shape[0] != matrix_prices.shape[0] and mask.size:
        raise ValueError("decision_mask must have one entry per step")

    n_steps, n_instruments = matrix_prices.shape
    lot_sizes = list(lots) if lots is not None else [1] * n_instruments
    latency = max(0, int(model_costs.latency_steps))
    state = ExecutionState(
        instrument_ids=instrument_list,
        lots=lot_sizes,
        costs=model_costs,
        cash=_money(model_costs.initial_cash),
    )
    equity_curve: list[float] = []
    exposures: list[float | None] = []
    warnings: list[str] = []
    turnover_notional = Decimal("0")
    if panels:
        warnings.append(f"auxiliary panels ignored by the execution model: {sorted(panels)}")
    stale_reported: set[str] = set()

    gate = TradingGate(rules) if rules is not None else None
    if gate and latency < 1:
        raise ValueError("gated execution requires at least one bar of latency")
    pending: dict[int, dict[str, float]] = {}
    if volumes is not None and np.shape(volumes) != matrix_prices.shape:
        raise ValueError("volume shape")
    def liquidity(row: int, name: str) -> float | None:
        if volumes is None:
            return None
        raw = float(volumes[row, instrument_list.index(name)])
        return raw if np.isfinite(raw) and raw > 0 else 0.0

    from . import audit
    tracing=audit.active()
    if tracing:
        audit.record("simulation",instruments=instrument_list,steps=n_steps,latency=latency)
    for step in range(n_steps):
        protected: set[str] = set()
        # -- mark to market with the quotes the market actually published ----
        marks: dict[str, Decimal] = {}
        for index, instrument in enumerate(instrument_list):
            quote = _quote(matrix_prices, matrix_available, step, index)
            if quote is not None:
                marks[instrument] = quote
        state.mark(marks)

        # -- protective exits first (stop wins on a tie) ---------------------
        if step > 0 and (model_costs.stop_loss_pct > 0 or model_costs.take_profit_pct > 0):
            for instrument in instrument_list:
                held = int(state.positions.get(instrument, 0))
                quote = marks.get(instrument)
                reference = state.average_cost.get(instrument, ZERO)
                if held <= 0 or quote is None or reference <= 0:
                    continue
                change = float(quote / reference) - 1.0
                stop_hit = (
                    model_costs.stop_loss_pct > 0 and change <= -model_costs.stop_loss_pct
                )
                take_hit = (
                    model_costs.take_profit_pct > 0 and change >= model_costs.take_profit_pct
                )
                reason = _resolve_tie(stop_hit, take_hit)
                if reason is None:
                    continue
                fill = state.execute(
                    OrderIntent(instrument, -held, reason=reason),
                    step=step,
                    price=quote,
                    volume=liquidity(step, instrument),
                )
                protected.add(instrument)
                if fill is not None:
                    turnover_notional += fill.notional

        # -- execute the decision made ``latency`` steps ago -----------------
        decision_step = step - latency
        due = pending.pop(step, None)
        if decision_step >= 0 and mask[decision_step] and (gate is None or due is not None):
            allowed = universe_by_step.get(decision_step) if universe_by_step else None
            target_row = weights[decision_step]
            live_targets: dict[str, float] = {}
            live_prices: dict[str, Decimal | None] = {}
            for index, instrument in enumerate(instrument_list):
                quote = marks.get(instrument)
                if quote is None:
                    if float(target_row[index]) > 0:
                        state.skipped.append(
                            {
                                "step": step,
                                "instrument_id": instrument,
                                "reason": "no_price",
                                "requested_weight": round(float(target_row[index]), 6),
                            }
                        )
                    live_targets[instrument] = 0.0
                    live_prices[instrument] = None
                    continue
                if allowed is not None and instrument not in allowed:
                    live_targets[instrument] = 0.0
                else:
                    live_targets[instrument] = float(target_row[index])
                live_prices[instrument] = quote

            if due is not None:
                live_targets = {name: (due.get(name, 0.0) if allowed is None or name in allowed else 0.0)
                                for name in instrument_list}
            for intent in state.plan(targets=live_targets, prices=live_prices):
                if intent.instrument_id in protected or (due is not None and intent.instrument_id not in due):
                    continue
                volume = liquidity(step, intent.instrument_id)
                fill = state.execute(intent, step=step, price=live_prices.get(intent.instrument_id), volume=volume)
                if fill is not None:
                    turnover_notional += fill.notional

        # Decide AFTER earlier orders have filled. Omitted symbols mean HOLD
        # quantities, not another rebalance to the previous target.
        if gate is not None and mask[step] and gate.due(step, int(sessions[step]) if sessions is not None else 0):
            equity = float(state.equity())
            held = {name: state.positions.get(name, 0) * float(state.last_price(name) or 0) / equity
                    if equity > 0 else 0.0 for name in instrument_list}
            admitted = gate.filter(step=step, held=held, instrument_order=instrument_list,
                                   targets=dict(zip(instrument_list, weights[step])))
            pending[step + latency] = {k: v for k, v in admitted.items() if abs(v - held[k]) > 1e-12}

        if tracing and mask[step]:
            audit.record("decision",step=step,target=weights[step],scheduled=pending.get(step+latency) if gate else None)
        # -- end-of-step equity ---------------------------------------------
        step_equity = float(state.equity())
        equity_curve.append(step_equity)
        # Exposure is what share of NAV is actually in the market. The report
        # could not answer "сколько времени стратегия была в рынке" because the
        # curve never recorded it, and a zero would have been a lie: it is a
        # measured value, so it is measured (report §«Как торговала модель»).
        position_value = float(state.position_value())
        exposures.append(
            round(position_value / step_equity, 6) if step_equity > 0 else None
        )
        for name in state.stale_positions():
            if name not in stale_reported:
                stale_reported.add(name)
                warnings.append(
                    f"{name}: позиция без известной цены не оценена (не подставлен ноль)"
                )

    drawdown = compute_drawdown(equity_curve)
    initial = float(model_costs.initial_cash)
    final = equity_curve[-1] if equity_curve else initial
    profit = final - initial
    fills = state.fill_log
    partials = [item for item in state.skipped if item.get("reason") == "partial_fill"]
    commission_total = sum((fill.commission for fill in fills), Decimal("0"))
    slippage_total = sum((fill.slippage for fill in fills), Decimal("0"))
    metrics = {
        "initial_cash": format(_money(model_costs.initial_cash), "f"),
        "final_equity": format(_money(Decimal(str(round(final, 2)))), "f"),
        "net_pnl": format(_money(Decimal(str(round(profit, 2)))), "f"),
        "net_pnl_pct": round(profit / initial if initial else 0.0, 6),
        "max_drawdown": round(max_drawdown(equity_curve), 6),
        "turnover": round(float(turnover_notional) / initial if initial else 0.0, 6),
        "trade_count": len(fills),
        "skipped_count": len(state.skipped),
        "steps": n_steps,
        "fill_rate": round(len(fills) / max(1, len(fills) + len(state.skipped)), 4),
        "partial_fills": len(partials),
        # ``fees_paid`` is the sum of commission and slippage; the two are also
        # reported apart because calling their sum "commission" overstated the
        # broker fee by the modelled market impact (audit R10, spec §4).
        "fees_paid": format(_money(state.fees_paid), "f"),
        "commission_paid": format(_money(commission_total), "f"),
        "slippage_paid": format(_money(slippage_total), "f"),
        "costs_bps_of_turnover": (
            format(
                (
                    (state.fees_paid / turnover_notional * Decimal(10_000))
                    if turnover_notional > 0
                    else Decimal(0)
                ).quantize(Decimal("0.01")),
                "f",
            )
        ),
        "realized_pnl": format(_money(state.realized_pnl), "f"),
        "unrealized_pnl": format(_money(state.unrealized_pnl()), "f"),
        "latency_steps": latency,
        "execution_impl_version": EXECUTION_IMPL_VERSION,
    }
    if tracing:
        for fill in fills:
            audit.record("fill",fill=fill.to_dict())
        for skipped in state.skipped:
            audit.record("skip",detail=skipped)
        audit.record("simulation_end",trades=len(fills),skips=len(state.skipped))
    return BacktestResult(
        equity=[
            {
                "step": index,
                "equity": round(float(value), 2),
                "exposure": exposures[index] if index < len(exposures) else None,
            }
            for index, value in enumerate(equity_curve)
        ],
        drawdown=drawdown,
        trades=fills,
        metrics=metrics,
        skipped=state.skipped[:500],
        warnings=warnings,
        costs={
            **model_costs.to_dict(),
            "round_trip_cost": round(model_costs.round_trip_cost, 8),
            "arithmetic": "decimal end to end",
            "execution": "decision at t, fill no earlier than t+latency",
            "tie_break": "stop_first",
            "lots": "real instrument lots",
            "partial_fills": "capped by max_participation of bar volume",
        },
    )


def simulate_single_instrument(
    *,
    instrument_id: str,
    signals: Iterable[float],
    prices: Sequence[float],
    available: Sequence[bool],
    costs: CostModel | None = None,
    lot: int = 1,
    volumes: Sequence[float] | None = None,
) -> BacktestResult:
    """Single-instrument convenience wrapper used by ``POST /api/simulations``."""
    signal_array = np.asarray(list(signals), dtype=np.float64)
    price_array = np.asarray(list(prices), dtype=np.float64).reshape(-1, 1)
    available_array = np.asarray(list(available), dtype=bool).reshape(-1, 1)
    if signal_array.size != price_array.shape[0]:
        raise ValueError("signals and prices must have the same length")
    weights = np.where(signal_array > 0, 1.0, 0.0).reshape(-1, 1)
    volume_array = None
    if volumes is not None:
        volume_array = np.asarray(list(volumes), dtype=np.float64).reshape(-1, 1)
        if volume_array.shape[0] != price_array.shape[0]:
            raise ValueError("volumes and prices must have the same length")
    return simulate_portfolio(
        {},
        weights,
        prices=price_array,
        available=available_array,
        decision_mask=np.ones(price_array.shape[0], dtype=bool),
        instrument_ids=[instrument_id],
        lots=[max(1, int(lot))],
        costs=costs,
        volumes=volume_array,
    )


def benchmark_weights(
    n_steps: int,
    n_instruments: int,
    *,
    kind: str,
    scores: np.ndarray | None = None,
    top_k: int = 5,
) -> np.ndarray:
    """Equal-weight / cash / top-k momentum benchmark targets.

    ``equal`` is a **constantly rebalanced** portfolio: the target is re-stated on
    every bar, so the executor buys and sells as prices drift. That is a valid
    strategy, but it is not "buy and hold": on the 27.09–16.12.2026 window it cost
    525× turnover and turned a −5 % market into −31 %.

    ``equal_buy_hold`` states the target **once** and then keeps the weights the
    portfolio has drifted to, which is what an investor who buys the basket and
    does nothing actually experiences. Both are reported, because the plan asks
    for them separately (prompt v2 §1.3, §8).
    """
    if n_steps <= 0 or n_instruments <= 0:
        return np.zeros((max(0, n_steps), max(0, n_instruments)), dtype=np.float64)
    if kind == "cash":
        return np.zeros((n_steps, n_instruments), dtype=np.float64)
    if kind == "equal":
        return np.full((n_steps, n_instruments), 1.0 / n_instruments, dtype=np.float64)
    if kind == "equal_buy_hold":
        # Only the first row is a decision; the executor applies the latency and
        # then holds. Later rows are zeros, which the trading gate turns into
        # "keep the current position" rather than "sell everything".
        weights = np.zeros((n_steps, n_instruments), dtype=np.float64)
        weights[0, :] = 1.0 / n_instruments
        return weights
    if kind == "momentum":
        weights = np.zeros((n_steps, n_instruments), dtype=np.float64)
        if scores is None:
            return np.full((n_steps, n_instruments), 1.0 / n_instruments, dtype=np.float64)
        effective = max(1, min(int(top_k), n_instruments))
        for step in range(n_steps):
            row = scores[step]
            if not np.any(np.isfinite(row)):
                continue
            order = np.argsort(np.where(np.isfinite(row), row, -np.inf))[::-1][:effective]
            weights[step, order] = 1.0 / effective
        return weights
    raise ValueError(f"unknown benchmark kind {kind!r}")


def lot_round_weights(
    weights: np.ndarray,
    prices: np.ndarray,
    equity: float,
    lots: Sequence[int],
) -> np.ndarray:
    """Round target weights to whole lots and renormalise to the original gross."""
    matrix = np.array(weights, dtype=np.float64, copy=True)
    for column in range(matrix.shape[1]):
        lot = max(1, int(lots[column])) if column < len(lots) else 1
        for row in range(matrix.shape[0]):
            price = prices[row, column]
            if not np.isfinite(price) or price <= 0 or equity <= 0:
                matrix[row, column] = 0.0
                continue
            lot_cost = price * lot
            if lot_cost <= 0:
                matrix[row, column] = 0.0
                continue
            desired = matrix[row, column] * equity
            lots_count = desired // lot_cost
            matrix[row, column] = float(lots_count * lot_cost / equity)
    return matrix


def project_risk(
    weights: np.ndarray,
    *,
    max_position_weight: float = 0.20,
    max_gross_exposure: float = 0.85,
    max_positions: int = 10,
) -> np.ndarray:
    """Independent risk projection applied *after* the policy output.

    Clips per-position weight, keeps only the largest ``max_positions``, and
    rescales gross exposure into ``max_gross_exposure``. Deterministic and
    monotone: identical input always yields identical output.
    """
    projected = np.array(weights, dtype=np.float64, copy=True)
    if projected.size == 0:
        return projected
    projected = np.where(np.isfinite(projected) & (projected > 0), projected, 0.0)
    if max_positions > 0 and projected.shape[1] > max_positions:
        for row in range(projected.shape[0]):
            order = np.argsort(-projected[row], kind="stable")
            keep = set(int(index) for index in order[:max_positions])
            for index in range(projected.shape[1]):
                if index not in keep:
                    projected[row, index] = 0.0
    if max_position_weight > 0:
        projected = np.minimum(projected, float(max_position_weight))
    if max_gross_exposure > 0:
        gross = projected.sum(axis=1, keepdims=True)
        scale = np.where(
            gross > max_gross_exposure, max_gross_exposure / np.maximum(gross, 1e-12), 1.0
        )
        projected = projected * scale
    return projected


__all__ = [
    "BACKTEST_IMPL_VERSION",
    "BacktestResult",
    "CostModel",
    "Trade",
    "benchmark_weights",
    "compute_drawdown",
    "cost_model_from_profile",
    "lot_round_weights",
    "max_drawdown",
    "project_risk",
    "simulate_portfolio",
    "simulate_single_instrument",
]
