from dataclasses import replace

import numpy as np
import pytest

from tests.test_rl_rules import flat_env
from tests.test_rl_trainer import _dataset_frame
from traider.research import features as F
from traider.research import rl
from traider.research import rl_trainer as RT
from traider.research import trainer as T


def temporal_env(categorical=False, hierarchical=False):
    base = flat_env()
    return rl.PortfolioEnv(
        features=base.features,
        prices=base.prices,
        available=base.available,
        tradable=base.tradable,
        config=replace(base.config, active_research=True, memory_lags=(1, 3, 6), categorical=categorical or hierarchical, hierarchical=hierarchical),
    )


def test_label_free_policy_sees_late_bars():
    frame = _dataset_frame(steps=80)
    params = dict(feature_ids=["ret_1"], horizon_bars=6, use_cache=False)
    supervised = T.build_panel(frame, **params)
    policy = T.build_panel(frame, **params, policy_observations_only=True)
    assert policy.steps[-1] > supervised.steps[-1]
    assert policy.available[-1].all()


def test_speculative_features_are_prefix_invariant():
    frame = _dataset_frame(steps=80)
    ids = F.preset_features("adaptive")
    full = F.compute_features(frame, ids)
    cutoff = frame["ts"].unique().sort()[60]
    prefix = F.compute_features(frame.filter(frame["ts"] <= cutoff), ids)
    assert prefix.equals(full.filter(full["ts"] <= cutoff))


def test_causal_memory_and_exact_hold():
    env = temporal_env()
    obs, _ = env.reset()
    assert len(obs) == env.config.observation_size
    env.features[1:] = 999
    assert np.array_equal(obs, env._observation())
    assert np.array_equal(env.action_to_targets(np.zeros(env.config.n_actions)), env._current_weights())
    assert np.array_equal(
        rl.categorical_action(env.n_instruments + 1, env.n_instruments), np.zeros(env.config.n_actions)
    )


@pytest.mark.parametrize("categorical,hierarchical,hrm", [(False, False, False), (True, False, False), (True, True, False), (True, True, True), (True, True, "context")])
def test_temporal_ppo_train_save_reload(tmp_path, categorical, hierarchical, hrm):
    pytest.importorskip("stable_baselines3")
    env = temporal_env(categorical, hierarchical)
    adapter = rl.PolicyAdapter("PPO", params={"n_steps": 16, "batch_size": 16, "n_epochs": 1})
    if hrm:
        adapter.params["architecture"] = "hrm"
    if hrm == "context":
        env = rl.PortfolioEnv(features=env.features, prices=env.prices, available=env.available,
                            tradable=env.tradable, config=replace(env.config, portfolio_context=True,
                                                                return_feature_index=0))
        adapter.params["architecture"] = "hrm_context"
    adapter.fit(env, total_timesteps=64, seed=17, eval_env=rl.PortfolioEnv(features=env.features, prices=env.prices, available=env.available, tradable=env.tradable, config=env.config) if hrm == "context" else temporal_env(categorical, hierarchical))
    obs, _ = env.reset()
    action = adapter.predict(obs)
    assert action.shape == env.action_space.shape
    assert np.isfinite(action).all()
    facts = adapter.save(tmp_path / "policy")
    loaded = rl.load_policy_artifact(
        dict(
            algorithm="PPO",
            path=facts["path"],
            checksum=facts["checksum"],
            instrument_ids=env._instrument_ids(),
            observation_size=env.config.observation_size,
        ),
        env=env,
    )
    assert loaded["loaded"]
    if hrm:
        assert adapter.diagnostics["architecture"] == "HRMPortfolioPolicy"
    assert adapter.diagnostics["curriculum"]["stages"][-1]["phase"] == "portfolio"


def test_research_profile_allows_concentration():
    c = RT.config_from_request(
        {
            "dataset": "demo",
            "algorithm": "PPO",
            "preset": "adaptive",
            "research_preset": "autonomous",
            "active_research": True,
        }
    )
    assert c.max_position_weight == c.max_gross_exposure == 1
    assert c.rebalance_bars == 1


def test_deadline_is_based_on_actual_fill():
    base = flat_env(n_steps=12, n_instruments=1)
    env = rl.PortfolioEnv(
        features=base.features,
        prices=base.prices,
        available=base.available,
        tradable=base.tradable,
        config=replace(
            base.config,
            memory_lags=(1, 3, 6),
            max_hold_bars=3,
            max_position_weight=1,
            max_gross_exposure=1,
            active_research=True,
        ),
        rules=base.rules,
    )
    env.reset()
    env.step(np.array([1.0, 0.0, 1.0]))
    assert len(env.history()) == 1
    for _ in range(3):
        env.step(np.zeros(3))
    assert len(env.history()) == 2
    assert not env._opened
    assert env._current_weights().sum() == 0


def test_autonomous_horizon_resolves_in_actual_bars():
    from traider.research.presets import resolve_run_limits

    assert resolve_run_limits("autonomous", {"interval_min": 60})["horizon_bars"] == 6
    assert resolve_run_limits("scalp_policy", {"interval_min": 5})["horizon_bars"] == 6


def test_active_research_checkpoint_prefers_economic_result():
    assert not rl.checkpoint_improves(-0.02, True, 0.0, False, prefer_active=True)
    assert rl.checkpoint_improves(0.0, False, -0.02, True, prefer_active=True)
    assert rl.checkpoint_improves(0.01, True, 0.0, False, prefer_active=True)
    assert rl.checkpoint_improves(0.0, True, 0.0, False, prefer_active=True)
    assert rl.checkpoint_improves(0.0, False, -0.02, True, prefer_active=False)
    assert not rl.checkpoint_improves(-0.03, True, -0.02, True, prefer_active=True)


def test_activity_distinguishes_inaction_from_execution():
    env = temporal_env()
    env.reset()
    env.step(np.zeros(env.config.n_actions))
    stats = env.metrics()
    assert stats["trade_count"] == 0
    assert stats["hold_decisions"] == 1
    assert stats["entry_requests"] == 0
    assert stats["activity_status"] == "no_entry"


def test_seed_aggregation_reports_inactive_runs():
    result = RT.aggregate([
        {"fold": 0, "seed": 17, "metrics": {"trade_count": 0, "net_pnl_pct": 0}},
        {"fold": 1, "seed": 17, "metrics": {"trade_count": 5, "net_pnl_pct": -0.05}},
    ])
    assert result["active_run_fraction"] == 0.5
    assert result["net_pnl_pct_mean"] == -0.025


def test_training_device_selection(monkeypatch):
    from traider.errors import ValidationError

    monkeypatch.setattr(rl, "gpu_available", lambda: False)
    assert rl.resolve_training_device("auto") == "cpu"
    assert rl.resolve_training_device("cpu") == "cpu"
    with pytest.raises(ValidationError, match="GPU недоступен"):
        rl.resolve_training_device("cuda")
    monkeypatch.setattr(rl, "gpu_available", lambda: True)
    assert rl.resolve_training_device("auto") == "cuda"
    assert rl.resolve_training_device("cuda") == "cuda"


def test_temporal_small_revision_is_not_hard_blocked():
    env = temporal_env()
    env.reset()
    action = np.zeros(env.config.n_actions)
    action[0] = 1
    action[-1] = 0.25
    assert env.action_to_targets(action)[0] > 0

def test_hierarchical_action_no_unrelated_rebalancing():
    env = temporal_env(hierarchical=True)
    obs, _ = env.reset()
    n = env.n_instruments
    obs[-3*n-2:-2*n-2] = [0.2, 0.3]
    obs[-2] = 0.5
    assert np.allclose(rl.hierarchical_action(0, obs, n), [0.325, 0.3, 0, 1])
    assert np.allclose(rl.hierarchical_action(5, obs, n), [0, 0.3, 0, 1])
    assert np.allclose(rl.hierarchical_action(6*n+1, obs, n), 0)
    obs[-n-2] = 0
    assert np.allclose(rl.hierarchical_action(0, obs, n), 0)


def test_hierarchical_policy_masks_impossible_actions():
    torch = pytest.importorskip("torch")
    from traider.research.attention import HierarchicalEncoder
    env = temporal_env(hierarchical=True)
    obs, _ = env.reset()
    n = env.n_instruments
    policy = HierarchicalEncoder(n, env.config.n_features, 1+len(env.config.memory_lags))
    obs[-n-2] = 0
    with torch.no_grad():
        logits, value = policy(torch.tensor(obs[None], dtype=torch.float32))
    assert logits.shape == (1, 6*n+2)
    assert torch.isfinite(value).all()
    assert (logits[0,:6] < -1e8).all()  # unavailable asset
    assert (logits[0,9:12] < -1e8).all()  # cannot sell absent position
    assert logits[0,6:9].min() > -1e8  # can buy second asset
    assert logits[0,-2] < -1e8  # cannot flatten empty portfolio
    assert logits[0,-1] > -1e8


def test_multiscale_candidates_prefix_invariant():
    frame = _dataset_frame(steps=100)
    ids = ["ret_12", "ret_24", "ret_36", "ret_72"]
    full = F.compute_features(frame, ids)
    cutoff = frame["ts"].unique().sort()[90]
    assert F.compute_features(frame.filter(frame["ts"] <= cutoff), ids).equals(full.filter(full["ts"] <= cutoff))


def test_skip_idle_inference_preserves_all_bars_and_trades():
    from unittest.mock import Mock
    from traider.research.trading_rules import TradingRules
    base = temporal_env(hierarchical=True)
    env = rl.PortfolioEnv(features=base.features, prices=base.prices, available=base.available,
                          tradable=base.tradable, config=base.config, rules=TradingRules(rebalance_bars=3))
    adapter = Mock()
    adapter.predict.return_value = np.array([0.1, 0, 0, 1])
    reference = rl.evaluate_policy(adapter, env, deterministic=False)
    calls = adapter.predict.call_count
    adapter.reset_mock()
    result = rl.evaluate_policy(adapter, env)
    assert result == reference
    assert 0 < adapter.predict.call_count == result["decisions"] < calls


def test_maximum_drawdown_penalty_is_not_repeated():
    base = temporal_env(hierarchical=True)
    prices = base.prices.copy()
    prices[2::2] *= 0.9
    env = rl.PortfolioEnv(features=base.features, prices=prices, available=base.available,
                          tradable=base.tradable, config=replace(base.config, drawdown_objective="maximum"))
    obs, _ = env.reset()
    while True:
        action = np.array([0.1, 0, 0, 1]) if env._step == 0 else np.zeros(4)
        obs, _, done, _, _ = env.step(action)
        if done:
            break
    metrics = env.metrics()
    assert metrics["max_drawdown"] < 0
    assert metrics["drawdown_penalty"] == pytest.approx(
        -metrics["max_drawdown"] * rl.DRAWDOWN_PENALTY, abs=1e-6)


def test_rl_report_explains_cost_and_exposure():
    env = temporal_env(hierarchical=True)
    env.reset()
    while True:
        action = np.array([0.1, 0, 0, 1]) if env._step == 0 else np.zeros(4)
        _, _, done, _, _ = env.step(action)
        if done:
            break
    metrics = env.metrics()
    assert metrics["trade_count"] > 0
    assert float(metrics["gross_pnl_before_costs"]) == pytest.approx(
        float(metrics["net_pnl"]) + float(metrics["fees_paid"]), abs=0.01)
    assert 0 < metrics["mean_exposure"] < 1


def test_hrm_context_is_causal_and_reports_position_pnl():
    base = temporal_env(hierarchical=True)
    env = rl.PortfolioEnv(features=base.features, prices=base.prices, available=base.available,
                         tradable=base.tradable, config=replace(base.config, portfolio_context=True,
                                                               return_feature_index=0))
    x, _ = env.reset()
    assert x.shape == env.observation_space.shape
    future = env.features[1:].copy()
    env.features[1:] = 9999
    assert np.array_equal(x, env._observation())
    env.features[1:] = future
    x, _, _, _, _ = env.step(np.array([0.1, 0, 0, 1]))
    assert np.isfinite(x).all()
    assert env._state.positions[env._instrument_ids()[0]] > 0
    tokens = x[:env.n_instruments * env.config.memory_width].reshape(
        env.n_instruments, 1+len(env.config.memory_lags), env.config.n_features+7)
    assert tokens[0, 0, env.config.n_features+3] < 0  # entry costs
    assert tokens[1, 0, env.config.n_features+3] == 0


def test_stop_loss_uses_known_mark_and_waits_for_tradable_quote():
    base = flat_env(n_steps=8, n_instruments=1)
    prices = base.prices.copy()
    prices[2:] = 90
    tradable = base.tradable.copy()
    tradable[3] = False
    env = rl.PortfolioEnv(features=base.features, prices=prices, available=base.available,
                         tradable=tradable, config=replace(base.config, memory_lags=(1,),
                         stop_loss_pct=0.05, max_position_weight=1, max_gross_exposure=1))
    env.reset()
    env.step(np.array([1.,0.,1.]))
    env.step(np.zeros(3))
    assert len(env.history()) == 1
    env.step(np.zeros(3))  # next quote is not tradable
    assert len(env.history()) == 1
    env.step(np.zeros(3))
    assert len(env.history()) == 2
    assert env.history()[-1]["side"] == "sell"
    assert int(env.history()[-1]["executed_at"]) == 4


def test_next_open_and_intrabar_stop_without_future_observation():
    base = flat_env(n_steps=8, n_instruments=1)
    opens = base.prices.copy()
    lows = base.prices.copy()
    opens[1, 0] = 105
    lows[1, 0] = 104
    lows[2, 0] = 90
    env = rl.PortfolioEnv(features=base.features, prices=base.prices, available=base.available,
                         tradable=base.tradable, opens=opens, lows=lows,
                         config=replace(base.config, memory_lags=(1,), stop_loss_pct=0.1,
                                        max_position_weight=1, max_gross_exposure=1))
    first, _ = env.reset()
    lows[1, 0] = 1
    assert np.array_equal(first, env._observation())
    lows[1, 0] = 104
    env.step(np.array([1.,0.,1.]))
    assert len(env.history()) == 1
    assert float(env.history()[0]["price"]) == 105
    env.step(np.zeros(3))
    assert len(env.history()) == 2
    assert env.history()[1]["reason"] == "stop_loss"
    assert 94 < float(env.history()[1]["price"]) < 95
