from dataclasses import replace

import numpy as np
import pytest

from tests.test_rl_rules import flat_env
from tests.test_rl_trainer import _dataset_frame
from traider.research import features as F
from traider.research import rl
from traider.research import rl_trainer as RT
from traider.research import trainer as T


def temporal_env(categorical=False):
    base = flat_env()
    return rl.PortfolioEnv(
        features=base.features,
        prices=base.prices,
        available=base.available,
        tradable=base.tradable,
        config=replace(base.config, active_research=True, memory_lags=(1, 3, 6), categorical=categorical),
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


@pytest.mark.parametrize("categorical", [False, True])
def test_temporal_ppo_train_save_reload(tmp_path, categorical):
    pytest.importorskip("stable_baselines3")
    env = temporal_env(categorical)
    adapter = rl.PolicyAdapter("PPO", params={"n_steps": 16, "batch_size": 16, "n_epochs": 1})
    adapter.fit(env, total_timesteps=64, seed=17, eval_env=temporal_env(categorical))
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
