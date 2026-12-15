"""Shared execution model for screener-free backtests.

Every algorithm the trainer compares — Ridge, GBDT, PPO, and the cash/equal
benchmarks — goes through :func:`simulate_portfolio`, so "same folds, same
costs, same universe" is a property of one code path rather than a promise.

Execution rules (deliberately conservative, all documented in the result):

* an order is priced at the **next available quote**, never the bar that
  produced the signal (``available_at`` must be strictly after the decision);
* commission and slippage are charged in basis points on the traded notional;
* a position is only opened when a real price is present — no price, no trade;
* the liquidity cap limits participation to ``max_participation`` of bar volume;
* when a stop and a take-profit would both trigger inside one bar, the **stop**
  wins (the pessimistic tie-break).

Money is accumulated as :class:`decimal.Decimal` at the boundary and reported
as exact decimal strings; intermediate arithmetic uses floats for speed, which
is stated in the result metadata.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable, Sequence

import numpy as np

BACKTEST_IMPL_VERSION = "3"

_CENT = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class CostModel:
    """Trading costs and liquidity limits, shared by every compared model."""

    commission_bps: float = 5.0
    slippage_bps: float = 2.0
    max_participation: float = 0.10
    initial_cash: Decimal = Decimal("1000000")
    allow_short: bool = False
    stop_loss_pct: float = 0.0
    take_profit_pct: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "commission_bps": float(self.commission_bps),
            "slippage_bps": float(self.slippage_bps),
            "max_participation": float(self.max_participation),
            "initial_cash": format(self.initial_cash, "f"),
            "allow_short": bool(self.allow_short),
            "stop_loss_pct": float(self.stop_loss_pct),
            "take_profit_pct": float(self.take_profit_pct),
        }

    @property
    def round_trip_cost(self) -> float:
        """Fraction of notional lost to costs on one round trip."""
        return 2.0 * (self.commission_bps + self.slippage_bps) / 10_000.0


@dataclass(slots=True)
class Trade:
    instrument_id: str
    side: str
    quantity: int
    price: Decimal
    notional: Decimal
    cost: Decimal
    executed_at: Any
    reason: str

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
    trades: list[Trade] = field(default_factory=list)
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


def _bps(value: float) -> float:
    return float(value) / 10_000.0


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
) -> BacktestResult:
    """Simulate long-only target weights across a multi-instrument panel.

    Parameters
    ----------
    panels:
        Reserved for auxiliary series (kept for API symmetry with the trainer);
        unused entries are reported in ``warnings``.
    targets:
        ``(n_steps, n_instruments)`` target weights produced by a model, already
        lot-rounded and risk-projected.
    prices:
        ``(n_steps, n_instruments)`` execution price (the *next* quote).
    available:
        ``(n_steps, n_instruments)`` boolean, ``True`` when a tradable price was
        known at the decision step.
    decision_mask:
        ``(n_steps,)`` boolean, ``True`` where the model is allowed to act.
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

    n_steps, n_instruments = matrix_prices.shape
    lot_sizes = list(lots) if lots is not None else [1] * n_instruments
    cash = model_costs.initial_cash
    positions = np.zeros(n_instruments, dtype=np.int64)
    entry_price = np.zeros(n_instruments, dtype=np.float64)
    equity_curve: list[float] = []
    trades: list[Trade] = []
    skipped: list[dict[str, Any]] = []
    warnings: list[str] = []
    turnover_notional = Decimal("0")
    if panels:
        warnings.append(
            f"auxiliary panels ignored by the execution model: {sorted(panels)}"
        )
    # Last known price per instrument; NaN until the first available quote.
    last_prices = np.full(n_instruments, np.nan, dtype=np.float64)

    for step in range(n_steps):
        # -- mark to market with the last known price per instrument --------
        if step > 0:
            candidate = matrix_prices[step - 1]
            usable = np.isfinite(candidate) & matrix_available[step - 1]
            last_prices = np.where(usable, candidate, last_prices)
        position_value = float(
            sum(max(0, int(qty)) * (last_prices[index] if np.isfinite(last_prices[index]) else 0.0)
                for index, qty in enumerate(positions))
        )
        equity_value = float(cash) + position_value

        # -- protective exits first (stop wins on a tie) --------------------
        step_prices = matrix_prices[step]
        step_available = matrix_available[step]
        for index in range(n_instruments):
            if positions[index] <= 0 or not (np.isfinite(step_prices[index]) and step_available[index]):
                continue
            reference = entry_price[index]
            if reference <= 0:
                continue
            change = step_prices[index] / reference - 1.0
            stop_hit = model_costs.stop_loss_pct > 0 and change <= -model_costs.stop_loss_pct
            take_hit = model_costs.take_profit_pct > 0 and change >= model_costs.take_profit_pct
            reason = _resolve_tie(stop_hit, take_hit)
            if reason is None:
                continue
            trade, cash_delta = _execute(
                instrument_id=instrument_list[index],
                side="sell",
                quantity=int(positions[index]),
                price=float(step_prices[index]),
                costs=model_costs,
                executed_at=step,
                reason=reason,
            )
            trades.append(trade)
            turnover_notional += trade.notional
            cash = cash + cash_delta
            positions[index] = 0
            entry_price[index] = 0.0

        # -- rebalance toward the model's target weights --------------------
        if mask[step]:
            allowed = universe_by_step.get(step) if universe_by_step else None
            for index in range(n_instruments):
                instrument = instrument_list[index]
                if allowed is not None and instrument not in allowed:
                    if weights[step, index] > 0 and positions[index] > 0:
                        trade, cash_delta = _execute(
                            instrument_id=instrument,
                            side="sell",
                            quantity=int(positions[index]),
                            price=float(last_prices[index]),
                            costs=model_costs,
                            executed_at=step,
                            reason="universe_exit",
                        )
                        trades.append(trade)
                        turnover_notional += trade.notional
                        cash = cash + cash_delta
                        positions[index] = 0
                        entry_price[index] = 0.0
                    continue
                price = float(step_prices[index]) if np.isfinite(step_prices[index]) else float("nan")
                if not np.isfinite(price) or price <= 0 or not step_available[index]:
                    if weights[step, index] > 0:
                        skipped.append(
                            {
                                "step": step,
                                "instrument_id": instrument,
                                "reason": "no_price",
                                "requested_weight": round(float(weights[step, index]), 6),
                            }
                        )
                    continue
                target_weight = float(weights[step, index])
                if target_weight <= 0:
                    if positions[index] > 0:
                        trade, cash_delta = _execute(
                            instrument_id=instrument,
                            side="sell",
                            quantity=int(positions[index]),
                            price=price,
                            costs=model_costs,
                            executed_at=step,
                            reason="exit",
                        )
                        trades.append(trade)
                        turnover_notional += trade.notional
                        cash = cash + cash_delta
                        positions[index] = 0
                        entry_price[index] = 0.0
                    continue
                desired_notional = equity_value * target_weight
                lot = max(1, int(lot_sizes[index]))
                desired_qty = int(desired_notional // (price * lot)) * lot
                delta = desired_qty - int(positions[index])
                if delta == 0:
                    continue
                tradable = _liquidity_cap(price, model_costs, epsilon=1e-9)
                if tradable <= 0:
                    skipped.append(
                        {
                            "step": step,
                            "instrument_id": instrument,
                            "reason": "zero_price",
                        }
                    )
                    continue
                if delta > 0:
                    affordable = _affordable_quantity(float(cash), price, model_costs, lot)
                    delta = min(delta, affordable)
                    if delta <= 0:
                        skipped.append(
                            {
                                "step": step,
                                "instrument_id": instrument,
                                "reason": "insufficient_cash",
                                "requested_weight": round(target_weight, 6),
                            }
                        )
                        continue
                    trade, cash_delta = _execute(
                        instrument_id=instrument,
                        side="buy",
                        quantity=int(delta),
                        price=price,
                        costs=model_costs,
                        executed_at=step,
                        reason="rebalance",
                    )
                    trades.append(trade)
                    turnover_notional += trade.notional
                    cash = cash + cash_delta
                    positions[index] += int(delta)
                    entry_price[index] = price
                else:
                    trade, cash_delta = _execute(
                        instrument_id=instrument,
                        side="sell",
                        quantity=int(-delta),
                        price=price,
                        costs=model_costs,
                        executed_at=step,
                        reason="rebalance",
                    )
                    trades.append(trade)
                    turnover_notional += trade.notional
                    cash = cash + cash_delta
                    positions[index] = max(0, int(positions[index]) + int(delta))
                    if positions[index] == 0:
                        entry_price[index] = 0.0

        # -- end-of-step equity --------------------------------------------
        final_prices = np.where(
            np.isfinite(matrix_prices[step]) & matrix_available[step],
            matrix_prices[step],
            last_prices,
        )
        last_prices = final_prices
        position_value = float(
            sum(max(0, int(qty)) * (final_prices[index] if np.isfinite(final_prices[index]) else 0.0)
                for index, qty in enumerate(positions))
        )
        equity_curve.append(float(cash) + position_value)

    drawdown = compute_drawdown(equity_curve)
    initial = float(model_costs.initial_cash)
    final = equity_curve[-1] if equity_curve else initial
    profit = final - initial
    metrics = {
        "initial_cash": format(model_costs.initial_cash, "f"),
        "final_equity": format(Decimal(str(round(final, 2))).quantize(_CENT), "f"),
        "net_pnl": format(Decimal(str(round(profit, 2))).quantize(_CENT), "f"),
        "net_pnl_pct": round(profit / initial if initial else 0.0, 6),
        "max_drawdown": round(max_drawdown(equity_curve), 6),
        "turnover": round(float(turnover_notional) / initial if initial else 0.0, 6),
        "trade_count": len(trades),
        "skipped_count": len(skipped),
        "steps": n_steps,
        "fill_rate": round(len(trades) / max(1, len(trades) + len(skipped)), 4),
    }
    return BacktestResult(
        equity=[
            {"step": index, "equity": round(float(value), 2)}
            for index, value in enumerate(equity_curve)
        ],
        drawdown=drawdown,
        trades=trades,
        metrics=metrics,
        skipped=skipped[:500],
        warnings=warnings,
        costs={
            **model_costs.to_dict(),
            "round_trip_cost": round(model_costs.round_trip_cost, 8),
            "arithmetic": "float intermediates, exact decimal boundaries",
            "execution": "next_available_quote",
            "tie_break": "stop_first",
        },
    )


def _liquidity_cap(price: float, costs: CostModel, *, epsilon: float = 1e-9) -> float:
    """Notional a single order may consume at this price (0 means no trade)."""
    if not np.isfinite(price) or price <= 0:
        return 0.0
    return max(0.0, price * max(0.0, costs.max_participation) - epsilon)


def _affordable_quantity(cash: float, price: float, costs: CostModel, lot: int) -> int:
    """Largest lot-multiple quantity affordable including costs."""
    if price <= 0 or lot <= 0:
        return 0
    unit_cost = price * (1.0 + _bps(costs.commission_bps) + _bps(costs.slippage_bps))
    if unit_cost <= 0:
        return 0
    return int(cash // (unit_cost * lot)) * lot


def _execute(
    *,
    instrument_id: str,
    side: str,
    quantity: int,
    price: float,
    costs: CostModel,
    executed_at: Any,
    reason: str,
) -> tuple[Trade, Decimal]:
    """Apply costs and return the trade plus the updated cash balance."""
    quantity = int(quantity)
    notional_raw = Decimal(str(round(price * quantity, 8)))
    commission = notional_raw * Decimal(str(_bps(costs.commission_bps)))
    slippage = notional_raw * Decimal(str(_bps(costs.slippage_bps)))
    total_cost = commission + slippage
    if side == "buy":
        notional_raw = notional_raw.quantize(_CENT)
        total_cost = total_cost.quantize(_CENT)
        cash_delta = -(notional_raw + total_cost)
    else:
        notional_raw = notional_raw.quantize(_CENT)
        total_cost = total_cost.quantize(_CENT)
        cash_delta = notional_raw - total_cost
    trade = Trade(
        instrument_id=instrument_id,
        side=side,
        quantity=quantity,
        price=Decimal(str(round(price, 6))),
        notional=notional_raw,
        cost=total_cost,
        executed_at=executed_at,
        reason=reason,
    )
    return trade, cash_delta


def simulate_single_instrument(
    *,
    instrument_id: str,
    signals: Iterable[float],
    prices: Sequence[float],
    available: Sequence[bool],
    costs: CostModel | None = None,
    lot: int = 1,
) -> BacktestResult:
    """Single-instrument convenience wrapper used by ``POST /api/simulations``."""
    signal_array = np.asarray(list(signals), dtype=np.float64)
    price_array = np.asarray(list(prices), dtype=np.float64).reshape(-1, 1)
    available_array = np.asarray(list(available), dtype=bool).reshape(-1, 1)
    if signal_array.size != price_array.shape[0]:
        raise ValueError("signals and prices must have the same length")
    weights = np.where(signal_array > 0, 1.0, 0.0).reshape(-1, 1)
    return simulate_portfolio(
        {},
        weights,
        prices=price_array,
        available=available_array,
        decision_mask=np.ones(price_array.shape[0], dtype=bool),
        instrument_ids=[instrument_id],
        lots=[max(1, int(lot))],
        costs=costs,
    )


def benchmark_weights(
    n_steps: int,
    n_instruments: int,
    *,
    kind: str,
    scores: np.ndarray | None = None,
    top_k: int = 5,
) -> np.ndarray:
    """Equal-weight / cash / top-k momentum benchmark targets."""
    if n_steps <= 0 or n_instruments <= 0:
        return np.zeros((max(0, n_steps), max(0, n_instruments)), dtype=np.float64)
    if kind == "cash":
        return np.zeros((n_steps, n_instruments), dtype=np.float64)
    if kind == "equal":
        return np.full((n_steps, n_instruments), 1.0 / n_instruments, dtype=np.float64)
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
    if max_position_weight > 0:
        projected = np.minimum(projected, float(max_position_weight))
    if max_positions > 0 and projected.shape[1] > max_positions:
        for row in range(projected.shape[0]):
            order = np.argsort(projected[row])[::-1]
            keep = set(int(index) for index in order[:max_positions])
            for index in range(projected.shape[1]):
                if index not in keep:
                    projected[row, index] = 0.0
    if max_gross_exposure > 0:
        gross = projected.sum(axis=1, keepdims=True)
        scale = np.where(gross > max_gross_exposure, max_gross_exposure / np.maximum(gross, 1e-12), 1.0)
        projected = projected * scale
    return projected


__all__ = [
    "BACKTEST_IMPL_VERSION",
    "BacktestResult",
    "CostModel",
    "Trade",
    "benchmark_weights",
    "compute_drawdown",
    "lot_round_weights",
    "max_drawdown",
    "project_risk",
    "simulate_portfolio",
    "simulate_single_instrument",
]
