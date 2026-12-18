"""Model-specific overlays for the net-exit experiment. No broker dependencies."""

import numpy as np

ENSEMBLES = ("CatBoostMean", "CatBoostConsensus")
ENSEMBLE_SEEDS = (17, 23, 41, 53, 71)


def aggregate(predictions, method):
    """Combine net exit forecasts in basis points. Dispersion is not a confidence interval."""
    p = np.asarray(predictions)
    if method not in ENSEMBLES or p.shape[0] != len(ENSEMBLE_SEEDS) or not np.isfinite(p).all():
        raise ValueError("invalid ensemble")
    mean = p.mean(axis=0)
    return mean if method == "CatBoostMean" else mean - p.std(axis=0)


RL = ("PPO", "SAC", "TD3", "A2C", "DQN")
MODELS = (
    "CatBoost",
    "Momentum",
    "MeanReversion",
    "Ridge",
    "ElasticNet",
    "Huber",
    "Quantile",
    "LightGBM",
    "RandomForest",
    "ExtraTrees",
    "HistGradientBoosting",
    *RL,
)


def base_model(seed):
    from catboost import CatBoostRegressor

    return CatBoostRegressor(
        iterations=100,
        depth=4,
        learning_rate=0.05,
        l2_leaf_reg=10,
        random_seed=seed,
        verbose=False,
        allow_writing_files=False,
        thread_count=1,
    )


def estimator(name, seed):
    from sklearn.ensemble import ExtraTreesRegressor, HistGradientBoostingRegressor, RandomForestRegressor
    from sklearn.linear_model import ElasticNet, HuberRegressor, Ridge

    if name == "LightGBM":
        from lightgbm import LGBMRegressor

        return LGBMRegressor(
            n_estimators=90,
            num_leaves=12,
            learning_rate=0.04,
            min_child_samples=80,
            n_jobs=1,
            verbosity=-1,
            random_state=seed,
        )
    if name == "Ridge":
        return Ridge(alpha=40)
    if name == "ElasticNet":
        return ElasticNet(alpha=0.08, l1_ratio=0.35, max_iter=1500)
    if name == "Huber":
        return HuberRegressor(epsilon=1.5, max_iter=300)
    if name == "Quantile":
        return HistGradientBoostingRegressor(
            loss="quantile",
            quantile=0.65,
            max_iter=75,
            max_leaf_nodes=12,
            random_state=seed,
            early_stopping=False,
        )
    if name == "RandomForest":
        return RandomForestRegressor(
            n_estimators=96, max_depth=6, min_samples_leaf=55, n_jobs=1, random_state=seed
        )
    if name == "ExtraTrees":
        return ExtraTreesRegressor(
            n_estimators=120, max_depth=8, min_samples_leaf=32, n_jobs=1, random_state=seed
        )
    if name == "HistGradientBoosting":
        return HistGradientBoostingRegressor(
            max_iter=80, max_leaf_nodes=10, l2_regularization=8, random_state=seed, early_stopping=False
        )
    raise ValueError("unknown overlay")


def actions(name, a):
    """Return size fraction and score adjustment (basis points)."""
    if name == "DQN":
        return np.array([0.0, 0.25, 0.5, 1.0])[np.asarray(a, dtype=int)], 0.0
    if name == "A2C":
        return np.array([0.2, 0.6, 1.0])[np.asarray(a, dtype=int)], 0.0
    u = np.clip((np.asarray(a) + 1) / 2, 0, 1)
    if name == "PPO":
        return 0.25 + 0.75 * u[..., 0], (u[..., 1] - 0.5) * 6
    if name == "SAC":
        return 0.1 + 0.9 * u[..., 0] ** 2, 0.0
    if name == "TD3":
        return 0.2 + 0.8 * u[..., 0], -5 * u[..., 1]
    raise ValueError("unknown action")


def policy(name, train, y, query, seed, steps):
    import gymnasium as gym
    import torch
    from stable_baselines3 import A2C, DQN, PPO, SAC, TD3
    from stable_baselines3.common.noise import NormalActionNoise

    class Entry(gym.Env):
        observation_space = gym.spaces.Box(-10.0, 10.0, shape=(train.shape[1],), dtype=np.float32)
        action_space = (
            gym.spaces.Discrete(4 if name == "DQN" else 3)
            if name in ("DQN", "A2C")
            else gym.spaces.Box(-1.0, 1.0, shape=(1 if name == "SAC" else 2,), dtype=np.float32)
        )

        def reset(self, *, seed=None, options=None):
            super().reset(seed=seed)
            self.i = int(self.np_random.integers(len(train)))
            return train[self.i], {}

        def step(self, action):
            size, bias = actions(name, action)
            edge = train[self.i, -1] * 10 + bias
            weight = size * (1 if edge >= 15 else 0.25) if edge > 2 else 0
            pnl = float(weight * y[self.i] / 100)
            downside = {"PPO": 0.1, "SAC": 0.2, "TD3": 0.05, "A2C": 0.15, "DQN": 0.25}[name]
            return np.zeros_like(train[self.i]), pnl - downside * max(0.0, -pnl), True, False, {}

    options = dict(seed=seed, device="cpu", gamma=0.0, policy_kwargs={"net_arch": [32, 32]})
    if name == "PPO":
        options.update(n_steps=128, batch_size=32, n_epochs=5, clip_range=0.15)
    elif name == "A2C":
        options.update(n_steps=32, learning_rate=0.0007, ent_coef=0.003)
    else:
        options.update(learning_starts=128, batch_size=64, buffer_size=8192, train_freq=4, gradient_steps=1)
        if name == "SAC":
            options.update(ent_coef=0.01, tau=0.01)
        if name == "TD3":
            options.update(policy_delay=2, action_noise=NormalActionNoise(np.zeros(2), np.full(2, 0.18)))
        if name == "DQN":
            options.update(target_update_interval=128, exploration_fraction=0.4)
    model = {"PPO": PPO, "A2C": A2C, "TD3": TD3, "DQN": DQN, "SAC": SAC}[name](
        "MlpPolicy", Entry(), **options
    )
    model.learn(total_timesteps=steps)
    with torch.no_grad():
        a = model.predict(query, deterministic=True)[0]
    return actions(name, a)


def overlay(name, x, y, q, base, day_index, seed, steps):
    if name not in MODELS:
        raise ValueError("unknown overlay")
    if name == "CatBoost":
        return base, np.ones_like(base)
    std = np.maximum(x.std(0), 1e-8)
    z = (x - x.mean(0)) / std
    test = (q - x.mean(0)) / std
    if name in RL:
        # Fit the observation generator only on earlier days. Never train a
        # policy on a base score fitted to that same outcome.
        boundary = np.unique(day_index)[len(np.unique(day_index)) // 2]
        before = day_index < boundary
        prior = base_model(seed).fit(x[before], y[before]).predict(x[~before], thread_count=1)
        eligible = prior > (-1 if name == "PPO" else 2)
        if not eligible.any():
            raise ValueError("no calibration candidates")

        def obs(features, score):
            return np.clip(np.column_stack([features, score / 10]), -10, 10).astype("float32")

        size, bias = policy(
            name, obs(z[~before], prior)[eligible], y[~before][eligible], obs(test, base), seed, steps
        )
        return base + bias, size
    if name == "Momentum":
        strength = np.tanh(0.6 * test[:, 1] + 0.4 * test[:, 6])
    elif name == "MeanReversion":
        strength = np.tanh(-test[:, 4])
    else:
        model = estimator(name, seed).fit(z, y)
        raw = model.predict(test)
        train = model.predict(z)
        strength = np.tanh((raw - train.mean()) / max(1.0, train.std()))
    return base + 2 * strength, 0.75 + 0.25 * strength
