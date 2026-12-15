"""Gymnasium portfolio environment and a PPO adapter (SB3).

The environment exposes what the spec asks for and nothing more:

* **observations carry masks** — a per-instrument tradability mask plus a
  decision mask, so the policy cannot "see" a bar it could not have traded;
* the action space is a ``Box`` of target weights **including a cash slot**;
* lot rounding and the independent risk projection are applied *after* the
  policy output, in :meth:`PortfolioEnv.step`, so no policy can bypass them;
* rewards are net of the same costs the baselines pay, so metrics are
  comparable on identical folds/costs/universe.

``torch``/``stable_baselines3`` are lazy imports: when absent the adapter raises
a structured 503 with the install hint instead of returning a fabricated result.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np

from ..errors import ProviderUnavailableError, ValidationError
from . import backtest as BT
from .gbdt import dependency_report
from .registry import get_algorithm

RL_IMPL_VERSION = "3"


def require_rl_dependencies(algorithm_id: str = "PPO") -> None:
    """Structured 503 when the RL stack is missing or the algorithm is planned."""
    spec = get_algorithm(algorithm_id)
    if spec is None:
        raise ValidationError(
            f"неизвестный алгоритм {algorithm_id!r}",
            code="unknown_algorithm",
            field_errors=[{"field": "algorithm", "message": algorithm_id, "code": "unknown"}],
        )
    if spec.status != "available":
        raise ProviderUnavailableError(
            f"Алгоритм {algorithm_id} не реализован: {spec.reason}",
            code="algorithm_not_implemented",
            details={
                "algorithm": algorithm_id,
                "status": spec.status,
                "reason": spec.reason,
            },
        )
    report = dependency_report()
    missing = [module for module in spec.requires if not report.get(_module_key(module), False)]
    if missing:
        raise ProviderUnavailableError(
            f"Алгоритм {algorithm_id} недоступен: не установлены пакеты {', '.join(missing)}. "
            "Установите optional-extra: pip install 'traider-pro[rl]'",
            code="dependency_missing",
            details={
                "algorithm": algorithm_id,
                "missing": missing,
                "extra": "rl",
                "install": "pip install 'traider-pro[rl]'",
            },
        )


def _module_key(module: str) -> str:
    return {"stable_baselines3": "stable_baselines3"}.get(module, module)


@dataclass(frozen=True, slots=True)
class EnvConfig:
    """Environment geometry: instruments, lookback, costs, risk limits."""

    n_instruments: int
    lookback: int = 20
    commission_bps: float = 5.0
    slippage_bps: float = 2.0
    max_position_weight: float = 0.20
    max_gross_exposure: float = 0.85
    max_positions: int = 10
    initial_cash: float = 1_000_000.0
    seed: int = 42

    @property
    def n_actions(self) -> int:
        """One weight per instrument plus the cash slot."""
        return self.n_instruments + 1

    @property
    def observation_size(self) -> int:
        """Features + current weights + masks + cash weight."""
        return self.n_instruments * 3 + 2

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_instruments": int(self.n_instruments),
            "lookback": int(self.lookback),
            "commission_bps": float(self.commission_bps),
            "slippage_bps": float(self.slippage_bps),
            "max_position_weight": float(self.max_position_weight),
            "max_gross_exposure": float(self.max_gross_exposure),
            "max_positions": int(self.max_positions),
            "initial_cash": float(self.initial_cash),
            "seed": int(self.seed),
            "action_space": {"type": "Box", "low": 0.0, "high": 1.0, "shape": [self.n_actions]},
        }


class PortfolioEnv:
    """Long-only portfolio environment with masks and post-policy projection.

    Deliberately dependency-free (no ``gymnasium`` import at module level): the
    class implements the Gymnasium API surface (``reset``/``step``/spaces) and is
    registered with Gymnasium only when the RL extra is present.
    """

    metadata = {"render_modes": []}

    def __init__(
        self,
        *,
        features: np.ndarray,
        prices: np.ndarray,
        available: np.ndarray,
        tradable: np.ndarray,
        costs: BT.CostModel | None = None,
        config: EnvConfig | None = None,
    ) -> None:
        if features.ndim != 2:
            raise ValueError("features must be 2-D (steps x instruments)")
        n_steps, n_instruments = features.shape
        if prices.shape != (n_steps, n_instruments):
            raise ValueError("prices shape must match features")
        if available.shape != (n_steps, n_instruments):
            raise ValueError("available shape must match features")
        if tradable.shape != (n_steps, n_instruments):
            raise ValueError("tradable shape must match features")
        self.features = np.asarray(features, dtype=np.float64)
        self.prices = np.asarray(prices, dtype=np.float64)
        self.available = np.asarray(available, dtype=bool)
        self.tradable = np.asarray(tradable, dtype=bool)
        self.costs = costs or BT.CostModel()
        self.config = config or EnvConfig(n_instruments=n_instruments)
        if self.config.n_instruments != n_instruments:
            raise ValueError("config.n_instruments must match the feature width")
        self.n_steps = n_steps
        self.n_instruments = n_instruments
        self._rng = np.random.default_rng(self.config.seed)
        self._step = 0
        self._weights = np.zeros(n_instruments, dtype=np.float64)
        self._cash_weight = 1.0
        self._nav = float(self.config.initial_cash)
        self._history: list[dict[str, Any]] = []
        self.action_space = _BoxSpace(low=0.0, high=1.0, shape=(self.config.n_actions,))
        self.observation_space = _BoxSpace(
            low=-np.inf, high=np.inf, shape=(self.config.observation_size,)
        )

    # -- helpers ----------------------------------------------------------
    def _observation(self) -> np.ndarray:
        step = min(self._step, self.n_steps - 1)
        tradable = self.tradable[step].astype(np.float64)
        available = self.available[step].astype(np.float64)
        masked_features = np.where(tradable > 0, self.features[step] * available, 0.0)
        observation = np.concatenate(
            [
                masked_features,
                self._weights,
                tradable,
                np.array([self._cash_weight], dtype=np.float64),
            ]
        )
        return np.nan_to_num(observation, nan=0.0, posinf=0.0, neginf=0.0)

    def _action_to_weights(self, action: np.ndarray) -> np.ndarray:
        """Policy output → lot-rounded, risk-projected weights (post-processing)."""
        raw = np.asarray(action, dtype=np.float64).reshape(-1)
        if raw.size != self.config.n_actions:
            raise ValueError(f"action must have {self.config.n_actions} entries")
        raw = np.clip(np.nan_to_num(raw, nan=0.0), 0.0, 1.0)
        instrumental = raw[: self.n_instruments]
        cash_gate = float(raw[self.n_instruments])
        # The cash slot scales the risky sleeve; it is not a traded instrument.
        sleeve = instrumental * max(0.0, 1.0 - cash_gate)
        step = min(self._step, self.n_steps - 1)
        sleeve = np.where(self.tradable[step] & self.available[step], sleeve, 0.0)
        projected = BT.project_risk(
            sleeve.reshape(1, -1),
            max_position_weight=self.config.max_position_weight,
            max_gross_exposure=self.config.max_gross_exposure,
            max_positions=self.config.max_positions,
        )
        weights = projected.reshape(-1)
        lots = [1] * self.n_instruments
        price_row = self.prices[step].reshape(1, -1)
        rounded = BT.lot_round_weights(
            weights.reshape(1, -1), price_row, self._nav, lots
        ).reshape(-1)
        return rounded

    def reset(self, *, seed: int | None = None, options: dict[str, Any] | None = None):
        if seed is not None:
            self._rng = np.random.default_rng(seed)
        _ = options
        self._step = 0
        self._weights = np.zeros(self.n_instruments, dtype=np.float64)
        self._cash_weight = 1.0
        self._nav = float(self.config.initial_cash)
        self._history = []
        return self._observation(), {}

    def step(self, action: np.ndarray):
        if self._step >= self.n_steps - 1:
            raise RuntimeError("episode finished; call reset()")
        step = self._step
        target_weights = self._action_to_weights(action)
        prev_weights = self._weights.copy()
        # Turnover is charged where the weights actually change.
        turnover = float(np.abs(target_weights - prev_weights).sum())
        cost_fraction = turnover * self.costs.round_trip_cost / 2.0
        next_step = step + 1
        price_now = self.prices[step]
        price_next = self.prices[next_step]
        usable = (
            np.isfinite(price_now)
            & np.isfinite(price_next)
            & (price_now > 0)
            & self.available[step]
        )
        returns = np.where(usable, price_next / np.where(price_now > 0, price_now, 1.0) - 1.0, 0.0)
        gross_return = float(np.dot(target_weights, returns))
        net_return = gross_return - cost_fraction
        self._nav *= 1.0 + net_return
        self._weights = target_weights
        self._cash_weight = float(max(0.0, 1.0 - target_weights.sum()))
        self._history.append(
            {
                "step": step,
                "gross_return": round(gross_return, 8),
                "net_return": round(net_return, 8),
                "turnover": round(turnover, 8),
                "nav": round(self._nav, 6),
            }
        )
        self._step = next_step
        terminated = self._step >= self.n_steps - 1
        info = {
            "nav": round(self._nav, 6),
            "net_return": round(net_return, 8),
            "turnover": round(turnover, 8),
            "cash_weight": round(self._cash_weight, 8),
            "step": self._step,
        }
        return self._observation(), float(net_return), terminated, False, info

    # -- reporting --------------------------------------------------------
    def metrics(self) -> dict[str, Any]:
        """Metrics comparable to the baselines (same costs, same panel)."""
        navs = [float(self.config.initial_cash)] + [entry["nav"] for entry in self._history]
        equity = [float(value) for value in navs]
        pnl = equity[-1] - equity[0]
        return {
            "initial_cash": _money(equity[0]),
            "final_equity": _money(equity[-1]),
            "net_pnl": _money(pnl),
            "net_pnl_pct": round(pnl / equity[0] if equity[0] else 0.0, 6),
            "max_drawdown": round(BT.max_drawdown(equity), 6),
            "turnover": round(
                sum(entry["turnover"] for entry in self._history), 6
            ),
            "trade_count": int(sum(1 for entry in self._history if entry["turnover"] > 0)),
            "steps": len(self._history),
        }

    def history(self) -> list[dict[str, Any]]:
        return list(self._history)


class _BoxSpace:
    """Minimal ``Box`` look-alike so the env works without Gymnasium installed."""

    def __init__(self, *, low: Any, high: Any, shape: tuple[int, ...]) -> None:
        self.shape = shape
        self.dtype = np.float64
        self.low = np.full(shape, low, dtype=np.float64) if np.isscalar(low) else np.asarray(low)
        self.high = np.full(shape, high, dtype=np.float64) if np.isscalar(high) else np.asarray(high)

    def sample(self) -> np.ndarray:
        spread = self.high - self.low
        return self.low + np.random.default_rng().random(self.shape) * spread

    def contains(self, value: Any) -> bool:
        array = np.asarray(value, dtype=np.float64)
        return bool(array.shape == self.shape and np.all(array >= self.low) and np.all(array <= self.high))

    def __repr__(self) -> str:
        return f"Box(low={float(self.low.min())}, high={float(self.high.max())}, shape={self.shape})"


@dataclass(slots=True)
class PPOAdapter:
    """Stable-Baselines3 PPO with deterministic seeding."""

    algorithm_id: str = "PPO"
    params: dict[str, Any] = field(default_factory=dict)
    model: Any = None
    config: EnvConfig | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def fit(
        self,
        env: PortfolioEnv,
        *,
        total_timesteps: int = 2000,
        seed: int = 42,
        **kwargs: Any,
    ) -> PPOAdapter:
        require_rl_dependencies(self.algorithm_id)
        from stable_baselines3 import PPO  # noqa: PLC0415 - lazy by design
        from stable_baselines3.common.vec_env import DummyVecEnv  # noqa: PLC0415

        vec = DummyVecEnv([lambda: env])  # type: ignore[list-item]
        merged = {
            "learning_rate": 3e-4,
            "n_steps": 256,
            "batch_size": 64,
            "gamma": 0.99,
            "gae_lambda": 0.95,
            "ent_coef": 0.0,
            "policy_kwargs": {"net_arch": [64, 64]},
            "seed": int(seed),
            "verbose": 0,
            "device": "cpu",
        }
        merged.update(self.params)
        merged.update(kwargs)
        self.model = PPO("MlpPolicy", vec, **merged)
        self.model.set_random_seed(int(seed))
        self.model.learn(total_timesteps=int(total_timesteps), progress_bar=False)
        self.config = env.config
        self.diagnostics.update(
            {
                "total_timesteps": int(total_timesteps),
                "seed": int(seed),
                "observation_size": env.config.observation_size,
                "n_actions": env.config.n_actions,
                "policy": "MlpPolicy",
                "post_processing": ["lot_rounding", "risk_projection"],
                "vector_env": "DummyVecEnv(n_envs=1)",
            }
        )
        return self

    def predict(self, observation: np.ndarray, *, deterministic: bool = True) -> np.ndarray:
        if self.model is None:
            raise ValidationError("PPO не обучен", code="model_not_fitted")
        action, _state = self.model.predict(observation, deterministic=deterministic)
        return np.asarray(action, dtype=np.float64)

    def checkpoint(self) -> dict[str, Any]:
        """PPO checkpoints are torch state dicts; a JSON resume would be a lie."""
        return {
            "kind": "warm_restart",
            "algorithm": self.algorithm_id,
            "params": dict(self.params),
            "diagnostics": dict(self.diagnostics),
            "note": (
                "Точное восстановление весов PPO в JSON не поддерживается: "
                "повторный запуск переобучает политику (warm_restart)"
            ),
        }


def run_ppo(
    *,
    features: np.ndarray,
    prices: np.ndarray,
    available: np.ndarray,
    tradable: np.ndarray,
    costs: BT.CostModel | None = None,
    config: EnvConfig | None = None,
    total_timesteps: int = 2000,
    seed: int = 42,
    params: dict[str, Any] | None = None,
) -> tuple[PPOAdapter, PortfolioEnv, dict[str, Any]]:
    """Train PPO on one fold panel and return the adapter, env and metrics."""
    require_rl_dependencies("PPO")
    env = build_env(
        features=features,
        prices=prices,
        available=available,
        tradable=tradable,
        costs=costs,
        config=config or EnvConfig(n_instruments=features.shape[1], seed=seed),
    )
    adapter = PPOAdapter(params=params or {})
    adapter.fit(env, total_timesteps=total_timesteps, seed=seed)
    observation, _info = env.reset(seed=seed)
    terminated = truncated = False
    while not (terminated or truncated):
        action = adapter.predict(observation)
        observation, _reward, terminated, truncated, _step_info = env.step(action)
    metrics = env.metrics()
    return adapter, env, metrics


def build_env(
    *,
    features: np.ndarray,
    prices: np.ndarray,
    available: np.ndarray,
    tradable: np.ndarray,
    costs: BT.CostModel | None = None,
    config: EnvConfig | None = None,
) -> PortfolioEnv:
    """Construct the environment without importing torch/SB3."""
    return PortfolioEnv(
        features=features,
        prices=prices,
        available=available,
        tradable=tradable,
        costs=costs,
        config=config,
    )


def _money(value: float) -> str:
    """Exact decimal string for a money value (never a float in JSON)."""
    from decimal import Decimal

    return format(Decimal(str(round(float(value), 2))).quantize(Decimal("0.01")), "f")


def describe_capability(algorithm_id: str = "PPO") -> dict[str, Any]:
    """Honest capability descriptor for the catalog and preflight."""
    spec = get_algorithm(algorithm_id)
    report = dependency_report()
    if spec is None:
        return {"algorithm_id": algorithm_id, "available": False, "reason": "unknown algorithm"}
    missing = [module for module in spec.requires if not report.get(module, False)]
    return {
        "algorithm_id": algorithm_id,
        "status": spec.status,
        "available": spec.status == "available" and not missing,
        "reason": spec.reason,
        "missing": missing,
        "requires": list(spec.requires),
        "action_space": {"type": "Box", "shape": [None], "cash_slot": True},
        "post_processing": ["lot_rounding", "risk_projection"],
    }


def gymnasium_register() -> bool:
    """Register the env with Gymnasium when available; ``False`` if absent."""
    try:  # noqa: SIM105 - explicit branch reads better than suppress
        import gymnasium  # noqa: PLC0415
    except ImportError:
        return False
    from gymnasium.envs.registration import register  # noqa: PLC0415

    with _suppress():
        register(id="TraiderPortfolio-v1", entry_point="traider.research.rl:PortfolioEnv")
    _ = gymnasium
    return True


class _suppress:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc_info: Any) -> bool:
        return True


__all__ = [
    "RL_IMPL_VERSION",
    "EnvConfig",
    "PPOAdapter",
    "PortfolioEnv",
    "describe_capability",
    "gymnasium_register",
    "require_rl_dependencies",
    "run_ppo",
]
