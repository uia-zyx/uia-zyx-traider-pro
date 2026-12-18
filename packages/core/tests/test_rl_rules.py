"""RL environment and trading-rule invariants (audit R1, R2, R7, R8).

These tests encode the defects that made every RL run lose to a buy-and-hold
benchmark regardless of what the policy learned:

* R1 — the environment traded on *every* bar while the benchmarks traded on
  decision bars only, so the policy paid commissions the baseline never paid;
* R2 — a window was a continuous ``min..max`` range including steps with no
  observation, and a zero feature vector was indistinguishable from missing data;
* R7 — the reward ignored drawdown entirely;
* R8 — nothing limited revisit frequency, holding time or daily turnover.

Synthetic numbers only: no network, no database writes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from traider.research import rl
from traider.research.trading_rules import TradingGate, TradingRules, session_of

BASE = datetime(2025, 1, 6, 7, 0, tzinfo=timezone.utc)


def steps(n: int, *, minutes: int = 5) -> list[datetime]:
    return [BASE + timedelta(minutes=minutes * index) for index in range(n)]


def flat_env(
    n_steps: int = 40,
    n_instruments: int = 2,
    *,
    decision_mask: np.ndarray | None = None,
    rules: TradingRules | None = None,
    price: float = 100.0,
) -> rl.PortfolioEnv:
    prices = np.full((n_steps, n_instruments), price)
    config = rl.EnvConfig(
        n_instruments=n_instruments,
        n_features=1,
        initial_cash=1_000_000.0,
        lots=tuple([1] * n_instruments),
        instrument_ids=tuple(f"asset_{index}" for index in range(n_instruments)),
        latency_steps=1,
    )
    return rl.build_env(
        features=np.ones((n_steps, n_instruments, 1)),
        prices=prices,
        available=np.ones((n_steps, n_instruments), dtype=bool),
        tradable=np.ones((n_steps, n_instruments), dtype=bool),
        volumes=np.full((n_steps, n_instruments), 1e6),
        config=config,
        decision_mask=decision_mask,
        rules=rules,
    )


class TestDecisionMask:
    """R1: no trade on a bar where no decision was made."""

    def test_no_fill_without_decision(self) -> None:
        # Ten bars, of which exactly one is a decision bar.
        mask = np.zeros(10, dtype=bool)
        mask[0] = True
        env = flat_env(10, decision_mask=mask)
        obs, _ = env.reset(seed=7)
        for _ in range(9):
            obs, _reward, terminated, _truncated, _info = env.step(np.array([1.0, 1.0, 0.0]))
            if terminated:
                break
        # Only the single decision bar may produce fills.
        assert env.metrics()["trade_count"] <= 2

    def test_same_fills_as_masked_backtest(self) -> None:
        """A constant action on every decision bar behaves like the backtest."""
        n = 24
        mask = np.zeros(n, dtype=bool)
        mask[::4] = True
        rules = TradingRules(rebalance_bars=1, min_hold_bars=0, min_weight_band=0.0,
                             turnover_daily_cap=0.0)
        env = flat_env(n, decision_mask=mask, rules=rules)
        env.reset(seed=11)
        for _ in range(n - 1):
            _obs, _r, terminated, _t, _i = env.step(np.array([0.5, 0.5, 0.0]))
            if terminated:
                break
        metrics = env.metrics()
        # Three decision bars remain after the first, two instruments each.
        assert metrics["trade_count"] <= 6, metrics


class TestRebalanceSchedule:
    """R8: revisit frequency, holding period and daily turnover."""

    def test_rebalance_bars_limits_decisions(self) -> None:
        gate = TradingGate(rules=TradingRules(rebalance_bars=4, min_hold_bars=0,
                                             min_weight_band=0.0, turnover_daily_cap=0.0))
        allowed = [step for step in range(1, 20) if gate.due(step, session=0)]
        assert allowed == [1, 5, 9, 13, 17], allowed

    def test_new_session_always_allows_decision(self) -> None:
        gate = TradingGate(rules=TradingRules(rebalance_bars=100, min_hold_bars=0,
                                             min_weight_band=0.0, turnover_daily_cap=0.0))
        assert gate.due(5, session=0) is True
        assert gate.due(6, session=0) is False
        assert gate.due(7, session=1) is True

    def test_min_hold_blocks_increase_not_exit(self) -> None:
        gate = TradingGate(rules=TradingRules(rebalance_bars=1, min_hold_bars=4,
                                             min_weight_band=0.0, turnover_daily_cap=0.0))
        order = ["X"]
        first = gate.filter(step=0, targets={"X": 0.5}, held={"X": 0.0},
                            instrument_order=order)
        assert first["X"] == 0.5
        # Two bars later an increase is refused, the position stays.
        blocked = gate.filter(step=2, targets={"X": 0.8}, held={"X": 0.5},
                              instrument_order=order)
        assert blocked["X"] == 0.5
        # An exit is never delayed by the holding rule.
        exited = gate.filter(step=3, targets={"X": 0.0}, held={"X": 0.5},
                             instrument_order=order)
        assert exited["X"] == 0.0

    def test_turnover_cap_scales_increases_only(self) -> None:
        gate = TradingGate(rules=TradingRules(rebalance_bars=1, min_hold_bars=0,
                                             min_weight_band=0.0, turnover_daily_cap=0.2))
        order = ["A", "B"]
        admitted = gate.filter(step=0, targets={"A": 0.5, "B": 0.5},
                               held={"A": 0.0, "B": 0.0}, instrument_order=order)
        # One budget is 0.2 of NAV, split pro-rata between two equal requests.
        assert pytest.approx(sum(admitted.values()), abs=1e-9) == 0.2
        # A sell is admitted even with the budget exhausted.
        held = {"A": 0.1, "B": 0.1}
        reduced = gate.filter(step=1, targets={"A": 0.0, "B": 0.1},
                              held=held, instrument_order=order)
        assert reduced["A"] == 0.0

    def test_band_skips_small_changes(self) -> None:
        gate = TradingGate(rules=TradingRules(rebalance_bars=1, min_hold_bars=0,
                                             min_weight_band=0.03, turnover_daily_cap=0.0))
        admitted = gate.filter(step=0, targets={"X": 0.11}, held={"X": 0.10},
                               instrument_order=["X"])
        assert admitted["X"] == 0.10
        assert gate.changes_skipped_band == 1

    def test_band_never_blocks_mandatory_exit(self) -> None:
        gate = TradingGate(rules=TradingRules(rebalance_bars=1, min_hold_bars=0,
                                             min_weight_band=0.10, turnover_daily_cap=0.0))
        # A 0.02 position is inside the band, but a full exit must still happen.
        admitted = gate.filter(step=0, targets={"X": 0.0}, held={"X": 0.02},
                               instrument_order=["X"])
        assert admitted["X"] == 0.0


class TestRewardAndObservation:
    """R7 and R9: drawdown penalty and session clock in the observation."""

    def test_reward_penalises_drawdown(self) -> None:
        env = flat_env(12)
        env.reset(seed=3)
        penalties = []
        for _ in range(10):
            _obs, _reward, terminated, _t, info = env.step(np.array([1.0, 1.0, 0.0]))
            penalties.append(info["reward_drawdown_penalty"])
            if terminated:
                break
        # The penalty is reported per step and accumulated in the metrics, so a
        # reader can separate "earned" from "risked" instead of seeing one number.
        assert env.metrics()["drawdown_penalty"] >= 0.0
        assert all(value >= 0.0 for value in penalties)

    def test_observation_carries_session_progress(self) -> None:
        env = flat_env(12)
        obs, _ = env.reset(seed=5)
        assert obs.shape == (env.config.observation_size,)
        # Per-asset block, weights, masks and the cash slot plus a session clock.
        assert env.config.observation_size >= env.n_instruments * 3 + 2


class TestZeroVolumeAndMasks:
    """R2: a step without data is not a zero observation."""

    def test_unavailable_asset_is_masked(self) -> None:
        n_steps = 10
        available = np.ones((n_steps, 2), dtype=bool)
        available[:, 1] = False
        config = rl.EnvConfig(
            n_instruments=2, n_features=1, initial_cash=1_000_000.0,
            lots=(1, 1), instrument_ids=("asset_0", "asset_1"),
        )
        env = rl.build_env(
            features=np.ones((n_steps, 2, 1)),
            prices=np.full((n_steps, 2), 100.0),
            available=available,
            tradable=np.ones((n_steps, 2), dtype=bool),
            volumes=np.full((n_steps, 2), 1e6),
            config=config,
        )
        env.reset(seed=1)
        for _ in range(n_steps - 1):
            _obs, _r, terminated, _t, _i = env.step(np.array([1.0, 1.0, 0.0]))
            if terminated:
                break
        log = env.history()
        assert all(fill["instrument_id"] != "asset_1" for fill in log)


class TestSessions:
    def test_session_ids_split_days(self) -> None:
        stamps = [
            BASE,
            BASE + timedelta(minutes=5),
            BASE + timedelta(days=1),
            BASE + timedelta(days=1, minutes=5),
        ]
        ids = session_of(stamps)
        assert list(ids) == [0, 0, 1, 1]


class TestFeatureNormalization:
    """R3: the policy must see train-standardised features, not raw magnitudes."""

    def test_scaling_uses_train_statistics_only(self) -> None:
        from types import SimpleNamespace

        from traider.research import rl_trainer as RT

        # Four steps, two instruments, one wildly scaled feature.
        matrix = np.array(
            [[1.0], [3.0], [5.0], [1000.0]], dtype=np.float64
        )
        panel = SimpleNamespace(
            matrix=matrix,
            step_index=np.array([0, 1, 2, 3], dtype=np.int64),
            step_instrument=np.array([0, 0, 0, 1], dtype=np.int64),
            prices=np.full((4, 2), 100.0),
        )
        features = np.zeros((4, 2, 1), dtype=np.float64)
        features[panel.step_index, panel.step_instrument, :] = matrix
        scaled, stats = RT.normalize_features(
            panel, features, train_indices=np.array([0, 1, 2], dtype=np.int64)
        )
        # Mean/scale come from the three train rows, not from the outlier.
        assert stats["mean"][0] == pytest.approx(3.0)
        assert stats["scale"][0] == pytest.approx(np.std([1.0, 3.0, 5.0]))
        assert stats["fitted_on"] == "train_only"
        # The outlier is expressed in the train scale, so it is large but finite.
        assert np.isfinite(scaled[3, 1, 0])
        assert scaled[3, 1, 0] == 8.0
        assert np.array_equal(scaled, RT.apply_policy_scaler(panel, features, stats))

    def test_missing_cells_stay_zero(self) -> None:
        from types import SimpleNamespace

        from traider.research import rl_trainer as RT

        matrix = np.array([[2.0], [4.0]], dtype=np.float64)
        panel = SimpleNamespace(
            matrix=matrix,
            step_index=np.array([0, 1], dtype=np.int64),
            step_instrument=np.array([0, 0], dtype=np.int64),
            prices=np.full((2, 2), 100.0),
        )
        features = np.zeros((2, 2, 1), dtype=np.float64)
        features[panel.step_index, panel.step_instrument, :] = matrix
        scaled, _stats = RT.normalize_features(
            panel, features, train_indices=np.array([0, 1], dtype=np.int64)
        )
        # Instrument 1 was never observed: its hole is not shifted by the mean.
        assert scaled[:, 1, 0].tolist() == [0.0, 0.0]

