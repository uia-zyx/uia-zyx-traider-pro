import numpy as np
import pytest

from traider.research import rl
from traider.research.overlays import actions


def test_discrete_and_continuous_actions():
    np.testing.assert_array_equal(actions("DQN", np.arange(4))[0], [0, 0.25, 0.5, 1.0])
    np.testing.assert_allclose(actions("A2C", np.arange(3))[0], [0.2, 0.6, 1.0])
    for name in ("PPO", "SAC", "TD3"):
        size, bias = actions(name, np.array([[-1.0, -1.0], [1.0, 1.0]]))
        assert np.all((size >= 0) & (size <= 1)) and np.isfinite(bias).all()


def test_permutation_and_mask():
    torch = pytest.importorskip("torch")
    pytest.importorskip("stable_baselines3")
    from traider.research.attention import MarketEncoder

    model = MarketEncoder(3, 2).eval()
    x = torch.tensor([[1.0, 2.0, 3.0, 5.0, 4.0, 8.0, 0.1, 0.2, 0.0, 1.0, 1.0, 0.0, 0.7, 0.3]])
    perm = [2, 3, 0, 1, 4, 5, 7, 6, 8, 10, 9, 11, 12, 13]
    a = model.forward_actor(x)
    torch.testing.assert_close(model.forward_actor(x[:, perm]), a[:, [1, 0, 2, 3]])
    assert a[0, 2] == 0
    x[:, 9:12] = 0
    torch.testing.assert_close(model.forward_actor(x), torch.tensor([[0.0, 0.0, 0.0, 1.0]]))


def test_two_stage_training_and_reload(tmp_path):
    torch = pytest.importorskip("torch")
    sb3 = pytest.importorskip("stable_baselines3")
    torch.set_num_threads(1)
    rng = np.random.default_rng(42)
    f = rng.normal(size=(64, 3, 2))
    p = 100 * np.exp(np.cumsum(f[:, :, 0] / 100, axis=0))
    env = rl.PortfolioEnv(
        features=f,
        prices=p,
        available=p > 0,
        tradable=p > 0,
        sessions=np.repeat(np.arange(8), 8),
        config=rl.EnvConfig(n_instruments=3, active_research=True),
        rules=rl.TradingRules(rebalance_bars=1, min_weight_band=0, min_hold_bars=0, turnover_daily_cap=0),
    )
    policy = rl.PolicyAdapter("PPO", params={"n_steps": 64})
    from copy import deepcopy

    policy.fit(env, total_timesteps=256, seed=17, eval_env=deepcopy(env), eval_freq=512)
    assert policy.diagnostics["evaluations"] == 2
    assert policy.diagnostics["best_checkpoint_restored"]
    info = policy.diagnostics["curriculum"]
    assert info["exploration_steps"] + info["correction_steps"] == 256
    assert 0 <= info["repeated_losses"] <= info["review_sessions"]
    obs, _ = env.reset()
    path = tmp_path / "model.zip"
    policy.model.save(path)
    restored = sb3.PPO.load(path, device="cpu")
    np.testing.assert_allclose(policy.predict(obs), restored.predict(obs, deterministic=True)[0])


def test_high_low_prefix_and_late_release():
    from traider.research.net_exit import context
    from traider.research.scalp import released_prefixes

    a = np.tile([100.0, 102.0, 98.0, 101.0, 100.0], (12, 2, 1))
    before = context(a, 5, True)
    a[5:, :, 1] = 1000
    a[5:, :, 2] = 1
    np.testing.assert_array_equal(before, context(a, 5, True))
    assert before.shape == (2, 17)
    assert context(a, 6, True)[0, 10] > before[0, 10]
    assert released_prefixes([4, 2, 3, 5, 6, 7], range(6)) == [0, 0, 0, 0, 3, 4]


def test_skip_unaffordable_lot_without_losing_slot():
    from traider.research.scalp import simulate

    a = np.tile([100.0, 100.0, 100.0, 100.0, 100.0], (3, 5, 1))
    scores = np.zeros((3, 5))
    scores[1] = [9, 8, 7, 6, 5]
    assert simulate([(a, scores)], [100000, 1, 1, 1, 1], 1)["trades"] == 4


def test_cross_section_waits_for_last_peer():
    from datetime import UTC, datetime, timedelta

    import polars as pl

    from traider.research.trainer import align_published_features

    t = datetime(2026, 1, 1, tzinfo=UTC)
    rows = []
    for i in range(5):
        for ticker in ("a", "b"):
            delay = 9 if i == 1 and ticker == "b" else 0
            rows.append(
                dict(
                    ts=t + timedelta(minutes=i * 5),
                    instrument_id=ticker,
                    available_at=t + timedelta(minutes=i * 5 + 5 + delay),
                    close=100 + i,
                    signal=i,
                )
            )
    frame = pl.DataFrame(rows)
    out = align_published_features(frame, frame, ["signal"], 5)
    assert out["signal"].to_list() == [0, 0, 0, 0, 0, 0, 3, 3, 4, 4]
    assert out["close"].to_list() == frame["close"].to_list()
    assert (out["available_at"] <= out["ts"] + timedelta(minutes=5)).all()
