"""Algorithm catalog — the single source of truth for "which model can run".

The spec forbids advertising SAC/TD3 just because the library is installed: an
algorithm is ``available`` only when its adapter exists and has passed the
end-to-end tests wired to the same job pipeline. Anything else is listed with an
explicit reason so the UI can disable it with a cause.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class AlgorithmSpec:
    algorithm_id: str
    label: str
    family: str
    status: str  # available | planned | incompatible
    reason: str
    requires: tuple[str, ...] = ()
    default_params: dict[str, object] = field(default_factory=dict)
    supported_horizons: tuple[int, ...] = (5, 15, 30, 60, 120, 180, 360)
    task: str = "ranking"  # ranking | portfolio
    needs_torch: bool = False


ALGORITHM_CATALOG: tuple[AlgorithmSpec, ...] = (
    AlgorithmSpec(
        algorithm_id="Ridge",
        label="Ridge (baseline)",
        family="linear",
        status="available",
        reason="Реализован на NumPy/Polars, обучается на train каждого fold",
        requires=(),
        default_params={"alpha": 1.0},
        task="ranking",
    ),
    AlgorithmSpec(
        algorithm_id="Momentum",
        label="Momentum baseline",
        family="rule",
        status="available",
        reason="Правило без обучения: ранжирование по причинному momentum-фактору",
        requires=(),
        default_params={"lookback": 20},
        task="ranking",
    ),
    AlgorithmSpec(
        algorithm_id="MeanReversion",
        label="Mean reversion baseline",
        family="rule",
        status="available",
        reason="Правило без обучения: z-score отклонения от скользящей средней",
        requires=(),
        default_params={"lookback": 30, "entry_z": 1.5},
        task="ranking",
    ),
    AlgorithmSpec(
        algorithm_id="LightGBM",
        label="LightGBM (cross-sectional ranking)",
        family="gbdt",
        status="available",
        reason="Адаптер с chronological folds и cross-sectional ranking",
        requires=("lightgbm",),
        default_params={"n_estimators": 200, "learning_rate": 0.05, "num_leaves": 31},
        task="ranking",
    ),
    AlgorithmSpec(
        algorithm_id="CatBoost",
        label="CatBoost (cross-sectional ranking)",
        family="gbdt",
        status="available",
        reason="Адаптер с chronological folds и cross-sectional ranking",
        requires=("catboost",),
        default_params={"iterations": 300, "learning_rate": 0.05, "depth": 6},
        task="ranking",
    ),
    AlgorithmSpec(
        algorithm_id="PPO",
        label="PPO (распределение портфеля)",
        family="rl",
        status="available",
        reason="Gymnasium-среда + SB3 PPO с масками, Box-пространством и risk projection",
        requires=("torch", "stable_baselines3", "gymnasium"),
        default_params={"total_timesteps": 2000, "learning_rate": 0.0003, "n_steps": 256},
        task="portfolio",
        needs_torch=True,
    ),
    AlgorithmSpec(
        algorithm_id="SAC",
        label="SAC",
        family="rl",
        status="planned",
        reason="Адаптер не реализован: добавление только после end-to-end тестов PPO-конвейера",
        requires=("torch", "stable_baselines3"),
        task="portfolio",
        needs_torch=True,
    ),
    AlgorithmSpec(
        algorithm_id="TD3",
        label="TD3",
        family="rl",
        status="planned",
        reason="Адаптер не реализован: добавление только после end-to-end тестов PPO-конвейера",
        requires=("torch", "stable_baselines3"),
        task="portfolio",
        needs_torch=True,
    ),
)


def get_algorithm(algorithm_id: str) -> AlgorithmSpec | None:
    for spec in ALGORITHM_CATALOG:
        if spec.algorithm_id == algorithm_id:
            return spec
    return None


def available_algorithms() -> list[AlgorithmSpec]:
    return [spec for spec in ALGORITHM_CATALOG if spec.status == "available"]


def dependency_available(module: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(module) is not None
