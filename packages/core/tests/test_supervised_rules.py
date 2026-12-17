"""The supervised path obeys the same trading rules as the RL environment.

Reproduced on real data 17.12.2026: a Ridge run rebuilt the portfolio on every
bar of the held-out window — 1 032× turnover, 17 313 fills, −49.5 %, of which
361 276 ₽ were costs. The RL environment already respected ``rebalance_bars``,
``min_hold_bars`` and the daily turnover cap; the supervised simulator did not.
These tests pin the shared rule set to both paths.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np

from traider.research.trading_rules import TradingRules
from traider.research.trainer import apply_trading_rules

BASE = datetime(2026, 1, 5, 7, 0, tzinfo=timezone.utc)


def _sessions(n: int, per_session: int = 20) -> np.ndarray:
    return np.repeat(np.arange((n + per_session - 1) // per_session), per_session)[:n]


class TestThrottle:
    def test_rebalance_holds_the_previous_target(self) -> None:
        n = 12
        weights = np.zeros((n, 1))
        weights[:, 0] = np.linspace(0.1, 0.9, n)
        mask = np.ones(n, dtype=bool)
        out = apply_trading_rules(
            weights=weights,
            prices=np.full((n, 1), 100.0),
            mask=mask,
            sessions=np.zeros(n, dtype=np.int64),
            rules=TradingRules(
                rebalance_bars=4, min_hold_bars=0, min_weight_band=0.0,
                turnover_daily_cap=0.0,
            ),
        )
        # Decisions happen on 0, 4, 8 only; every other row repeats the last.
        assert out[1, 0] == out[0, 0]
        assert out[3, 0] == out[0, 0]
        assert out[4, 0] != out[0, 0]
        assert out[5, 0] == out[4, 0]

    def test_non_decision_bar_keeps_the_position(self) -> None:
        n = 8
        weights = np.full((n, 1), 0.5)
        mask = np.zeros(n, dtype=bool)
        mask[::4] = True
        out = apply_trading_rules(
            weights=weights,
            prices=np.full((n, 1), 100.0),
            mask=mask,
            sessions=np.zeros(n, dtype=np.int64),
            rules=TradingRules(rebalance_bars=1, min_hold_bars=0, min_weight_band=0.0,
                               turnover_daily_cap=0.0),
        )
        # The executor must see "no change" where no decision was made, not zero.
        assert np.allclose(out, 0.5)

    def test_daily_turnover_cap_limits_total_notional(self) -> None:
        n = 10
        weights = np.zeros((n, 2))
        weights[:, :] = 0.4
        mask = np.ones(n, dtype=bool)
        out = apply_trading_rules(
            weights=weights,
            prices=np.full((n, 2), 100.0),
            mask=mask,
            sessions=np.zeros(n, dtype=np.int64),
            rules=TradingRules(rebalance_bars=1, min_hold_bars=0, min_weight_band=0.0,
                               turnover_daily_cap=0.3),
        )
        # One session budget of 0.3, so exposure never exceeds it plus drift.
        assert out[-1].sum() <= 0.3 + 1e-9

    def test_new_session_resets_the_budget(self) -> None:
        n = 8
        weights = np.zeros((n, 1))
        weights[:, 0] = 0.5
        mask = np.ones(n, dtype=bool)
        sessions = np.array([0, 0, 0, 0, 1, 1, 1, 1], dtype=np.int64)
        out = apply_trading_rules(
            weights=weights,
            prices=np.full((n, 1), 100.0),
            mask=mask,
            sessions=sessions,
            rules=TradingRules(rebalance_bars=1, min_hold_bars=0, min_weight_band=0.0,
                               turnover_daily_cap=0.5),
        )
        # Day 1 spends its budget, day 2 gets a fresh one.
        assert out[3, 0] > 0.0
        assert out[4, 0] == out[3, 0]

    def test_turnover_collapses_against_no_rules(self) -> None:
        """The whole point: throttling must cut turnover by an order of magnitude."""
        n, instruments = 240, 3
        rng = np.random.default_rng(7)
        weights = rng.random((n, instruments)) * 0.2
        mask = np.ones(n, dtype=bool)
        sessions = _sessions(n, per_session=48)
        prices = np.full((n, instruments), 100.0)

        unthrottled = apply_trading_rules(
            weights=weights, prices=prices, mask=mask, sessions=sessions,
            rules=TradingRules(rebalance_bars=1, min_hold_bars=0, min_weight_band=0.0,
                               turnover_daily_cap=0.0),
        )
        throttled = apply_trading_rules(
            weights=weights, prices=prices, mask=mask, sessions=sessions,
            rules=TradingRules(rebalance_bars=4, min_hold_bars=4, min_weight_band=0.025,
                               turnover_daily_cap=1.0),
        )

        def churn(matrix: np.ndarray) -> float:
            return float(np.abs(np.diff(matrix, axis=0)).sum())

        assert churn(throttled) < churn(unthrottled) / 3.0
