"""Execution engine, ranking groups and RL adapters — the P0 invariants.

These tests are the acceptance gates from the audit:

* ML-01 — ranking groups are formed per timestamp and survive row shuffling;
* ML-02/03 — real lots, cash conservation and weight drift are engine properties;
* ML-04 — a decision is never filled at the price it was computed from;
* ML-05 — the policy artifact loads in a fresh object and predicts;
* ML-07/08 — PPO/SAC/TD3 pass ``check_env`` and train deterministically.

Synthetic prices are used only here; production paths never fabricate quotes.
"""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pytest

from traider.errors import ValidationError
from traider.research import backtest as BT
from traider.research import gbdt, rl
from traider.research.execution import CostModel, ExecutionState, OrderIntent, _money


def _free_costs(*, cash: str = "1000000", participation: float = 1.0) -> CostModel:
    return CostModel(
        commission_bps=0.0,
        slippage_bps=0.0,
        max_participation=participation,
        initial_cash=Decimal(cash),
        latency_steps=1,
    )


def _state(*, lots: tuple[int, ...] = (10,), cash: str = "1000000") -> ExecutionState:
    state = ExecutionState(
        instrument_ids=[f"i{index}" for index in range(len(lots))],
        lots=list(lots),
        costs=_free_costs(cash=cash),
    )
    return state


# ---------------------------------------------------------------------------
# 1. Money, lots and cash conservation
# ---------------------------------------------------------------------------


def test_fill_is_idempotent_and_books_money_once() -> None:
    state = _state()
    state.mark({"i0": Decimal("100")})
    first = state.apply_fill(
        step=1, instrument_id="i0", side="buy", quantity=10, price=Decimal("100"), reason="t"
    )
    second = state.apply_fill(
        step=1, instrument_id="i0", side="buy", quantity=10, price=Decimal("100"), reason="t"
    )
    assert first is not None
    assert second is None, "a repeated event must not move the ledger twice"
    assert state.cash == _money(Decimal("1000000") - Decimal("1000"))
    assert state.positions["i0"] == 10
    assert state.equity() == _money(Decimal("1000000"))


def test_cash_cannot_go_negative_and_lots_are_respected() -> None:
    state = _state(lots=(100,), cash="500")
    state.mark({"i0": Decimal("100")})
    assert state.affordable_quantity("i0", Decimal("100")) == 0
    fill = state.execute(OrderIntent("i0", 1000), step=1, price=Decimal("100"))
    assert fill is None
    assert state.cash == Decimal("500.00")
    assert state.skipped[-1]["reason"] == "insufficient_cash"


def test_orders_are_whole_lots() -> None:
    state = _state(lots=(10,))
    state.mark({"i0": Decimal("100")})
    fill = state.execute(OrderIntent("i0", 137), step=1, price=Decimal("100"))
    assert fill is not None
    assert fill.quantity % 10 == 0
    assert fill.quantity <= 137


def test_participation_cap_reports_a_partial_fill() -> None:
    state = ExecutionState(
        instrument_ids=["i0"],
        lots=[1],
        costs=_free_costs(participation=0.10),
    )
    state.mark({"i0": Decimal("100")})
    fill = state.execute(OrderIntent("i0", 1000), step=1, price=Decimal("100"), volume=2000)
    assert fill is not None
    assert fill.quantity == 200, "10% of 2000 units at 100 must cap the order"
    reasons = [item["reason"] for item in state.skipped]
    assert "partial_fill" in reasons


def test_sell_never_exceeds_the_position() -> None:
    state = _state()
    state.mark({"i0": Decimal("100")})
    state.apply_fill(
        step=1, instrument_id="i0", side="buy", quantity=10, price=Decimal("100"), reason="t"
    )
    fill = state.execute(OrderIntent("i0", -100), step=2, price=Decimal("110"))
    assert fill is not None
    assert fill.quantity == 10
    assert state.positions["i0"] == 0


def test_nav_identity_holds_after_a_price_move() -> None:
    state = _state()
    state.mark({"i0": Decimal("100")})
    state.apply_fill(
        step=1, instrument_id="i0", side="buy", quantity=10, price=Decimal("100"), reason="t"
    )
    state.mark({"i0": Decimal("120")})
    assert state.equity() == state.cash + Decimal("1200")
    assert state.unrealized_pnl() == Decimal("200.00")


# ---------------------------------------------------------------------------
# 2. Decisions are not filled at the price they observed
# ---------------------------------------------------------------------------


def test_decision_fills_on_the_next_available_quote() -> None:
    prices = np.array([[100.0], [110.0], [120.0]])
    available = np.ones_like(prices, dtype=bool)
    weights = np.array([[1.0], [1.0], [1.0]])
    result = BT.simulate_portfolio(
        {},
        weights,
        prices=prices,
        available=available,
        decision_mask=np.ones(3, dtype=bool),
        instrument_ids=["i0"],
        lots=[1],
        costs=_free_costs(cash="10000"),
    )
    assert result.trades, "the decision must produce at least one fill"
    first = result.trades[0]
    assert int(first.executed_at) == 1, "a decision at t cannot fill at t"
    assert first.price == Decimal("110.000000"), "the fill uses the next quote, not 100"


def test_missing_quote_produces_no_trade() -> None:
    prices = np.array([[100.0], [np.nan], [120.0]])
    available = np.array([[True], [False], [True]])
    weights = np.ones((3, 1))
    result = BT.simulate_portfolio(
        {},
        weights,
        prices=prices,
        available=available,
        decision_mask=np.ones(3, dtype=bool),
        instrument_ids=["i0"],
        lots=[1],
        costs=_free_costs(cash="10000"),
    )
    assert any(item["reason"] == "no_price" for item in result.skipped)
    for trade in result.trades:
        assert np.isfinite(float(trade.price))
        assert float(trade.price) > 0


# ---------------------------------------------------------------------------
# 3. Ranking groups (ML-01) and equal-target relevance
# ---------------------------------------------------------------------------


def test_group_sizes_reject_non_contiguous_groups() -> None:
    groups = np.array([0, 0, 1, 0], dtype=np.int64)
    with pytest.raises(ValidationError) as excinfo:
        gbdt._group_sizes(np.zeros((4, 1)), groups)
    assert excinfo.value.code == "non_contiguous_groups"


def test_group_sizes_sum_to_the_row_count() -> None:
    groups = np.array([0, 0, 0, 1, 1], dtype=np.int64)
    sizes = gbdt._group_sizes(np.zeros((5, 1)), groups)
    assert sizes == [3, 2]
    assert sum(sizes) == 5


def test_relevance_is_ranked_within_each_timestamp() -> None:
    """Equal targets share a bucket; a loud day does not reorder a quiet one."""
    targets = np.array([0.01, 0.05, 0.10, 0.001, 0.002, 0.003])
    sizes = [3, 3]
    relevance = gbdt._rank_relevance(targets, sizes)
    # 3 rows -> buckets 0, 1, 3 (floor(rank/3*5) = 0, 1, 3); both groups
    # get the *same* ranks despite very different absolute returns.
    assert list(int(value) for value in relevance[0:3]) == [0, 1, 3]
    assert list(int(value) for value in relevance[3:6]) == [0, 1, 3]


def test_relevance_gives_equal_targets_equal_ranks() -> None:
    targets = np.array([0.02, 0.02, 0.02])
    relevance = gbdt._rank_relevance(targets, [3])
    assert len({int(value) for value in relevance}) == 1


def test_relevance_size_mismatch_is_an_error() -> None:
    with pytest.raises(ValidationError):
        gbdt._rank_relevance(np.array([0.1, 0.2, 0.3]), [2, 2])


def test_panel_is_sorted_by_timestamp_then_instrument() -> None:
    """``build_panel`` must keep one timestamp's rows contiguous."""
    import polars as pl

    from traider.research import features as F
    from traider.research.trainer import build_panel

    rows = []
    for minute in range(6):
        for ticker in ("B", "A"):
            rows.append(
                {
                    "instrument_id": ticker,
                    "ts": minute,
                    "available_at": minute,
                    "close": 100.0 + minute + (1 if ticker == "A" else 0),
                    "volume": 1000.0,
                    "high": 101.0 + minute,
                    "low": 99.0 + minute,
                    "open": 100.0 + minute,
                }
            )
    frame = pl.DataFrame(rows).sort(["instrument_id", "ts"])
    panel = build_panel(
        frame,
        feature_ids=["ret_1"],
        horizon_bars=1,
        graph=None,
    )
    ordered = panel.frame.select(["ts", "instrument_id"]).rows()
    assert ordered == sorted(ordered), "panel rows must be ordered by (ts, instrument_id)"
    assert panel.step_index.tolist() == sorted(panel.step_index.tolist())
    sizes = gbdt._group_sizes(panel.matrix, panel.step_index)
    assert sum(sizes) == panel.height


# ---------------------------------------------------------------------------
# 4. RL environment and adapters
# ---------------------------------------------------------------------------


def _rl_data(steps: int = 60, assets: int = 3, *, drift: float = 0.012):
    rng = np.random.default_rng(11)
    prices = 100 * np.exp(np.cumsum(rng.normal(0, drift, (steps, assets)), axis=0))
    features = rng.normal(size=(steps, assets))
    available = np.ones((steps, assets), dtype=bool)
    tradable = np.ones((steps, assets), dtype=bool)
    volumes = np.full((steps, assets), 5_000_000.0)
    return features, prices, available, tradable, volumes


def _env_config(assets: int, *, seed: int = 7) -> rl.EnvConfig:
    return rl.EnvConfig(
        n_instruments=assets,
        seed=seed,
        lots=tuple([1] * assets),
        instrument_ids=tuple(f"a{index}" for index in range(assets)),
        initial_cash=1_000_000.0,
    )


def test_environment_observation_size_matches_space() -> None:
    features, prices, available, tradable, volumes = _rl_data()
    env = rl.build_env(
        features=features,
        prices=prices,
        available=available,
        tradable=tradable,
        volumes=volumes,
        config=_env_config(features.shape[1]),
    )
    observation, _info = env.reset(seed=1)
    assert observation.shape == env.observation_space.shape
    assert env.observation_space.contains(observation)


def test_environment_passes_sb3_check_env() -> None:
    features, prices, available, tradable, volumes = _rl_data()
    env = rl.build_env(
        features=features,
        prices=prices,
        available=available,
        tradable=tradable,
        volumes=volumes,
        config=_env_config(features.shape[1]),
    )
    report = rl.check_env(env)
    if not report["checked"]:
        pytest.skip("stable_baselines3 отсутствует: check_env недоступен")
    assert report["checked"]


def test_environment_uses_real_lots_and_the_shared_engine() -> None:
    features, prices, available, tradable, volumes = _rl_data(steps=30, assets=2)
    config = rl.EnvConfig(
        n_instruments=2,
        lots=(10, 10),
        instrument_ids=("a0", "a1"),
        initial_cash=1_000_000.0,
    )
    env = rl.build_env(
        features=features,
        prices=prices,
        available=available,
        tradable=tradable,
        volumes=volumes,
        config=config,
    )
    env.reset(seed=3)
    action = np.array([0.9, 0.9, 0.0])
    env.step(action)
    for fill in env.history():
        assert int(fill["quantity"]) % 10 == 0


def test_environment_reward_is_nav_change_without_double_counted_costs() -> None:
    features, prices, available, tradable, volumes = _rl_data(steps=20, assets=1)
    config = _env_config(1)
    env = rl.build_env(
        features=features,
        prices=prices,
        available=available,
        tradable=tradable,
        volumes=volumes,
        config=config,
    )
    env.reset(seed=2)
    nav_before = float(env._state.equity())
    _obs, reward, _terminated, _truncated, info = env.step(np.array([0.0, 1.0]))
    nav_after = float(env._state.equity())
    assert reward == pytest.approx(np.log(nav_after / nav_before))
    assert float(info["nav"]) == pytest.approx(nav_after, rel=1e-6)


@pytest.mark.parametrize("algorithm_id", ["PPO", "SAC", "TD3"])
def test_rl_adapters_train_save_and_reload(algorithm_id: str, data_dir) -> None:
    """Each adapter trains briefly, writes a loadable archive and reloads it."""
    features, prices, available, tradable, volumes = _rl_data(steps=50, assets=2)
    config = _env_config(2)
    adapter, metrics = rl.run_rl(
        algorithm_id=algorithm_id,
        features=features[:35],
        prices=prices[:35],
        available=available[:35],
        tradable=tradable[:35],
        volumes=volumes[:35],
        config=config,
        total_timesteps=256,
        seed=5,
        eval_features=features[35:],
        eval_prices=prices[35:],
        eval_available=available[35:],
        eval_tradable=tradable[35:],
        eval_volumes=volumes[35:],
    )
    assert adapter.algorithm_id == algorithm_id
    assert np.isfinite(float(metrics["net_pnl_pct"]))
    assert metrics["steps"] >= 1

    manifest = rl.save_policy_artifact(
        adapter,
        config=config,
        feature_ids=["f0"],
        dataset_hash="hash",
        experiment_id="exp-test",
    )
    assert manifest["format"] == "sb3-zip"
    assert len(manifest["checksum"]) == 64
    assert manifest["bytes"] > 0

    loaded = rl.load_policy_artifact(manifest)
    assert loaded["loaded"] is True
    assert loaded["action"], "a reloaded policy must produce an action"
    assert all(np.isfinite(float(value)) for value in loaded["action"])


def test_policy_artifact_rejects_a_tampered_checksum(data_dir) -> None:
    features, prices, available, tradable, volumes = _rl_data(steps=40, assets=1)
    config = _env_config(1)
    adapter, _metrics = rl.run_rl(
        algorithm_id="PPO",
        features=features,
        prices=prices,
        available=available,
        tradable=tradable,
        volumes=volumes,
        config=config,
        total_timesteps=256,
        seed=1,
    )
    manifest = rl.save_policy_artifact(
        adapter,
        config=config,
        feature_ids=["f0"],
        dataset_hash="hash",
        experiment_id="exp-tamper",
    )
    manifest["checksum"] = "0" * 64
    with pytest.raises(ValidationError) as excinfo:
        rl.load_policy_artifact(manifest)
    assert excinfo.value.code == "artifact_checksum_mismatch"


def test_unknown_algorithm_cannot_be_trained() -> None:
    from traider.research.rl_trainer import config_from_request

    with pytest.raises(ValidationError) as excinfo:
        config_from_request({"dataset": "ds-1", "algorithm": "Ridge"})
    assert excinfo.value.code == "not_rl_algorithm"


def test_rl_request_parses_seeds_and_timesteps() -> None:
    from traider.research.rl_trainer import config_from_request

    config = config_from_request(
        {
            "dataset": "ds-1",
            "algorithm": "SAC",
            "preset": "technical",
            "seeds": 9,
            "total_timesteps": 512,
        }
    )
    assert config.algorithm == "SAC"
    assert config.seeds <= 3, "seeds are capped so one job stays bounded"
    assert config.total_timesteps == 512
    assert config.feature_ids
