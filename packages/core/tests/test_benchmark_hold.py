"""Benchmarks must be comparable: buy & hold is not a constant rebalance.

On the 27.09–16.12.2026 window the "equal" baseline showed −31 % while the twenty
instruments themselves fell 5.0 %. The difference was not market movement: the
baseline re-stated equal weights on every bar, so the executor bought and sold as
prices drifted — 525× turnover, 44 455 fills. An investor who buys the basket and
does nothing experiences the −5 %, not the −31 %.

Both are legitimate strategies and both are now reported, but a report that shows
only the rebalanced one overstates the opportunity. These tests pin the
distinction.
"""

from __future__ import annotations

import numpy as np

from traider.research import backtest as BT
from traider.research.execution import _money


def _simulate(kind: str, prices: np.ndarray, *, mask: np.ndarray | None = None):
    n_steps, n_instruments = prices.shape
    weights = BT.benchmark_weights(n_steps, n_instruments, kind=kind)
    decision_mask = (
        np.ones(n_steps, dtype=bool) if mask is None else mask
    )
    return BT.simulate_portfolio(
        {},
        weights,
        prices=prices,
        available=np.ones_like(prices, dtype=bool),
        decision_mask=decision_mask,
        instrument_ids=[f"a{index}" for index in range(n_instruments)],
        lots=[1] * n_instruments,
        costs=BT.CostModel(
            commission_bps=5.0,
            slippage_bps=2.0,
            initial_cash=_money("1000000"),
            latency_steps=1,
        ),
    )


class TestBuyAndHold:
    def test_moving_prices_do_not_generate_rebalancing_fills(self) -> None:
        """A drifting market must not make buy & hold trade every bar."""
        n = 60
        # One instrument doubles, the other halves: constant rebalancing must
        # trade a lot here, holding must not.
        prices = np.zeros((n, 2))
        prices[:, 0] = np.linspace(100.0, 200.0, n)
        prices[:, 1] = np.linspace(100.0, 50.0, n)

        single = np.zeros(n, dtype=bool)
        single[0] = True
        held = _simulate("equal_buy_hold", prices, mask=single)
        rebalanced = _simulate("equal", prices)

        assert held.metrics["trade_count"] <= 4, held.metrics
        assert rebalanced.metrics["trade_count"] > held.metrics["trade_count"]

    def test_buy_and_hold_keeps_the_exposure(self) -> None:
        n = 40
        prices = np.full((n, 2), 100.0)
        single = np.zeros(n, dtype=bool)
        single[0] = True
        result = _simulate("equal_buy_hold", prices, mask=single)
        final = float(result.metrics["final_equity"])
        # Flat prices: the result is the cost of one entry, and the position must
        # actually exist. A zero here would mean the gate blocked the one trade.
        assert result.metrics["trade_count"] >= 1, result.metrics
        assert 950_000 < final <= 1_000_001
        assert result.metrics["turnover"] < 1.0

    def test_hold_beats_rebalance_on_flat_prices_with_costs(self) -> None:
        """With costs, doing nothing must dominate churning on the same path."""
        n = 60
        prices = np.full((n, 2), 100.0)
        single = np.zeros(n, dtype=bool)
        single[0] = True
        held = _simulate("equal_buy_hold", prices, mask=single)
        churn = _simulate("equal", prices)
        assert float(held.metrics["fees_paid"]) <= float(churn.metrics["fees_paid"])


class TestBenchmarkKinds:
    def test_all_declared_kinds_exist(self) -> None:
        for kind in ("cash", "equal", "equal_buy_hold", "momentum"):
            weights = BT.benchmark_weights(10, 3, kind=kind)
            assert weights.shape == (10, 3)

    def test_buy_hold_states_the_target_once(self) -> None:
        weights = BT.benchmark_weights(5, 4, kind="equal_buy_hold")
        assert np.allclose(weights[0], 0.25)
        assert np.allclose(weights[1:], 0.0)
