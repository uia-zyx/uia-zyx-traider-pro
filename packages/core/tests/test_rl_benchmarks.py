"""The RL comparison must include a passive baseline.

``_benchmarks`` compared the policy only against strategies that also rebalance
on a schedule (cash, equal, momentum). Beating those is not the same as beating
an investor who buys the basket once and holds: on the 27.09–16.12.2026 window
the rebalanced equal-weight baseline lost 31 % while the same basket held lost
9 %. A policy reported as "better than the benchmarks" could still have been
worse than doing nothing, and the UI had no row to show it.

These tests pin that ``equal_buy_hold`` exists, trades once, and is measured on
the same window and costs as the rest.
"""

from __future__ import annotations

import numpy as np

from traider.research import backtest as BT
from traider.research import rl_trainer as RLT
from traider.research.trading_rules import TradingRules


def _window(n_steps: int = 120, instruments: int = 3) -> RLT.DenseWindow:
    rng = np.random.default_rng(11)
    walk = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.004, size=(n_steps, instruments)), axis=0))
    return RLT.DenseWindow(
        features=np.zeros((n_steps, instruments, 1), dtype=np.float64),
        prices=walk,
        available=np.ones((n_steps, instruments), dtype=bool),
        tradable=np.ones((n_steps, instruments), dtype=bool),
        volumes=None,
        start=0,
        end=n_steps - 1,
        sessions=np.repeat(np.arange(n_steps // 10 + 1), 10)[:n_steps].astype(np.int64),
    )


def _config() -> RLT.RLConfig:
    return RLT.RLConfig(dataset="ds_test", algorithm="PPO", interval_min=15)


class TestRLBenchmarks:
    def test_buy_and_hold_is_present(self) -> None:
        window = _window()
        decision = np.arange(0, window.n_steps, 4)
        result = RLT._benchmarks(window, config=_config(), decision_steps=decision)
        assert "equal_buy_hold" in result

    def test_buy_and_hold_trades_once(self) -> None:
        window = _window()
        decision = np.arange(0, window.n_steps, 4)
        result = RLT._benchmarks(window, config=_config(), decision_steps=decision)
        bought = int(result["equal_buy_hold"]["trade_count"])
        rebalanced = int(result["equal"]["trade_count"])
        assert bought <= 2 * window.prices.shape[1]
        assert bought < rebalanced

    def test_all_kinds_share_one_cost_model(self) -> None:
        window = _window()
        decision = np.arange(0, window.n_steps, 4)
        result = RLT._benchmarks(window, config=_config(), decision_steps=decision)
        # Cash cannot trade at all, so its cost is zero by construction; every
        # other baseline must have paid something on this path.
        assert float(result["cash"]["fees_paid"]) == 0.0
        for kind in ("equal", "equal_buy_hold", "momentum"):
            assert float(result[kind]["fees_paid"]) > 0.0

    def test_the_supplied_rule_set_governs_the_schedule(self) -> None:
        window = _window()
        decision = np.arange(0, window.n_steps)
        slow = RLT._benchmarks(
            window,
            config=_config(),
            decision_steps=decision,
            rules=TradingRules(rebalance_bars=16, min_hold_bars=0, min_weight_band=0.0,
                               turnover_daily_cap=0.0),
        )
        fast = RLT._benchmarks(
            window,
            config=_config(),
            decision_steps=decision,
            rules=TradingRules(rebalance_bars=1, min_hold_bars=0, min_weight_band=0.0,
                               turnover_daily_cap=0.0),
        )
        assert float(slow["equal"]["trade_count"]) < float(fast["equal"]["trade_count"])


class TestRLReportSteps:
    def test_step_labels_are_timestamps_not_indexes(self) -> None:
        """A step→label list of integers turns every fill into its own "day".

        A real PPO run reported «1 648 дней со сделками» on a 174-session test
        window, because the report was given step indexes and read each one as a
        calendar date.
        """
        from datetime import date, timedelta

        start = date(2026, 1, 5)
        steps = [(start + timedelta(days=index // 8)).isoformat() for index in range(400)]
        from traider.research.report import build_trading_report

        fills = [
            {"instrument_id": "a", "side": "buy", "quantity": 1, "price": "100",
             "notional": "100", "commission": "1", "executed_at": 0},
            {"instrument_id": "a", "side": "sell", "quantity": 1, "price": "100",
             "notional": "100", "commission": "1", "executed_at": 399},
        ]
        report = build_trading_report(
            metrics={"initial_cash": "1000000", "final_equity": "1000000",
                     "net_pnl": "0", "turnover": 0.001},
            equity=[{"step": 0, "equity": 1000000.0, "exposure": 0.5}],
            fills=fills,
            skipped=[],
            steps=steps,
        )
        # Two fills on two distinct sessions, not two hundred "days".
        assert report.behaviour["days_traded"] <= 2
        assert len(report.per_day) <= 50
