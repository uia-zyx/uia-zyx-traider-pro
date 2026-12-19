"""Algorithm catalog — the single source of truth for "which model can run".

The spec forbids advertising a model just because the library is installed: an
algorithm is ``available`` only when its adapter exists and has been wired to the
same job pipeline. Anything else is listed with an explicit reason so the UI can
disable it with a cause.

The catalog also separates two numbers that used to be conflated:

* ``observation_intervals`` — bar intervals the trainer can actually read
  (the intervals the market layer can build);
* ``prediction_horizons`` — forecast horizons expressed in **days** for the
  screener and in **bars** for research.

Both are served to the UI, so a "10-minute" horizon can no longer leak into a
"30 minutes" catalogue entry or vice versa.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class ParamSpec:
    """One typed parameter, rendered by the UI without hand-written JSON."""

    name: str
    label: str
    kind: str  # int | float | bool | enum
    default: Any
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    options: tuple[str, ...] = ()
    help: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "label": self.label,
            "kind": self.kind,
            "default": self.default,
        }
        if self.minimum is not None:
            payload["minimum"] = self.minimum
        if self.maximum is not None:
            payload["maximum"] = self.maximum
        if self.step is not None:
            payload["step"] = self.step
        if self.options:
            payload["options"] = list(self.options)
        if self.help:
            payload["help"] = self.help
        return payload


@dataclass(frozen=True, slots=True)
class AlgorithmSpec:
    algorithm_id: str
    label: str
    family: str
    status: str  # available | planned | incompatible
    reason: str
    requires: tuple[str, ...] = ()
    default_params: dict[str, object] = field(default_factory=dict)
    observation_intervals: tuple[int, ...] = (1, 5, 10, 15, 30, 60, 120, 180, 360)
    prediction_horizons: tuple[int, ...] = (1, 3, 5, 10, 20, 30)
    task: str = "ranking"  # ranking | regression | portfolio
    needs_torch: bool = False
    param_schema: tuple[ParamSpec, ...] = ()
    input_schema: str = "X[N,F] — наблюдения панели, N инструментов, F признаков"
    output_schema: str = "score на инструмент"
    limitations: tuple[str, ...] = ()
    supports_resume: bool = False
    artifact_format: str = "json"

    def to_dict(self) -> dict[str, Any]:
        return {
            "algorithm_id": self.algorithm_id,
            "label": self.label,
            "family": self.family,
            "status": self.status,
            "reason": self.reason,
            "requires": list(self.requires),
            "default_params": dict(self.default_params),
            "observation_intervals": [int(item) for item in self.observation_intervals],
            "prediction_horizons": [int(item) for item in self.prediction_horizons],
            "task": self.task,
            "needs_torch": bool(self.needs_torch),
            "param_schema": [item.to_dict() for item in self.param_schema],
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "limitations": list(self.limitations),
            "supports_resume": bool(self.supports_resume),
            "artifact_format": self.artifact_format,
        }


ALGORITHM_CATALOG: tuple[AlgorithmSpec, ...] = (
    AlgorithmSpec(
        algorithm_id="Ridge",
        label="Ridge (baseline)",
        family="linear",
        status="available",
        reason="Реализован на NumPy/Polars, обучается только на train-строках фолда",
        requires=(),
        default_params={"alpha": 1.0},
        task="ranking",
        param_schema=(
            ParamSpec("alpha", "Регуляризация", "float", 1.0, 1e-6, 1e6, 0.1),
        ),
        input_schema="X[N,F] — наблюдения панели",
        output_schema="ожидаемая доходность на инструмент",
        limitations=("Линейная модель: не ловит нелинейные взаимодействия",),
        artifact_format="json",
    ),
    AlgorithmSpec(
        algorithm_id="Momentum",
        label="Momentum baseline",
        family="rule",
        status="available",
        reason="Правило без обучения: рейтинг по накопленному momentum-доходу",
        requires=(),
        default_params={"lookback": 20},
        task="ranking",
        param_schema=(
            ParamSpec("lookback", "Окно momentum, баров", "int", 20, 2, 240, 1),
        ),
        input_schema="история цен инструмента",
        output_schema="score на инструмент",
        artifact_format="json",
    ),
    AlgorithmSpec(
        algorithm_id="MeanReversion",
        label="Mean reversion baseline",
        family="rule",
        status="available",
        reason="Правило без обучения: z-score отклонения от средней",
        requires=(),
        default_params={"lookback": 30, "entry_z": 1.5},
        task="ranking",
        param_schema=(
            ParamSpec("lookback", "Окно средней, баров", "int", 30, 5, 240, 1),
            ParamSpec("entry_z", "Порог z-score", "float", 1.5, 0.1, 5.0, 0.1),
        ),
        input_schema="история цен инструмента",
        output_schema="score на инструмент",
        artifact_format="json",
    ),
    AlgorithmSpec(
        algorithm_id="LightGBM",
        label="LightGBM (cross-sectional ranking)",
        family="gbdt",
        status="available",
        reason="LambdaRank на хронологических фолдах, группы по timestamp",
        requires=("lightgbm",),
        default_params={"n_estimators": 200, "learning_rate": 0.05, "num_leaves": 31},
        task="ranking",
        param_schema=(
            ParamSpec("n_estimators", "Число деревьев", "int", 200, 10, 3000, 10),
            ParamSpec("learning_rate", "Скорость обучения", "float", 0.05, 0.001, 1.0, 0.001),
            ParamSpec("num_leaves", "Листьев в дереве", "int", 31, 2, 255, 1),
        ),
        input_schema="X[N,F], группы timestamp",
        output_schema="score на акцию",
        limitations=("Нужны полные cross-section группы",),
        artifact_format="json+booster",
    ),
    AlgorithmSpec(
        algorithm_id="CatBoost",
        label="CatBoost (cross-sectional ranking)",
        family="gbdt",
        status="available",
        reason="YetiRank на хронологических фолдах, группы по timestamp",
        requires=("catboost",),
        default_params={"iterations": 300, "learning_rate": 0.05, "depth": 6},
        task="ranking",
        param_schema=(
            ParamSpec("iterations", "Итераций", "int", 300, 10, 5000, 10),
            ParamSpec("learning_rate", "Скорость обучения", "float", 0.05, 0.001, 1.0, 0.001),
            ParamSpec("depth", "Глубина дерева", "int", 6, 1, 12, 1),
        ),
        input_schema="X[N,F], группы timestamp",
        output_schema="score на акцию",
        limitations=("Нужны полные cross-section группы",),
        artifact_format="json+booster",
    ),
    AlgorithmSpec(
        algorithm_id="ElasticNet",
        label="ElasticNet (регуляризованная регрессия)",
        family="linear",
        status="available",
        reason="L1+L2 на масштабированной матрице фолда, выбор на train+validation",
        requires=("sklearn",),
        default_params={"alpha": 0.001, "l1_ratio": 0.5, "max_iter": 5000},
        task="ranking",
        param_schema=(
            ParamSpec("alpha", "Сила регуляризации", "float", 0.001, 1e-8, 10.0, 0.001),
            ParamSpec("l1_ratio", "Доля L1", "float", 0.5, 0.0, 1.0, 0.05),
            ParamSpec("max_iter", "Максимум итераций", "int", 5000, 100, 50000, 100),
        ),
        input_schema="X[N,F] — наблюдения панели",
        output_schema="ожидаемая доходность на инструмент",
        limitations=("Линейная модель: взаимодействия признаков не ловит",),
        artifact_format="json",
    ),
    AlgorithmSpec(
        algorithm_id="Huber",
        label="Huber (устойчивая регрессия)",
        family="linear",
        status="available",
        reason="Устойчива к выбросам в доходности: потери Хубера вместо квадратичных",
        requires=("sklearn",),
        default_params={"epsilon": 1.35, "alpha": 0.0001, "max_iter": 200},
        task="ranking",
        param_schema=(
            ParamSpec("epsilon", "Порог Хубера", "float", 1.35, 1.0, 3.0, 0.05),
            ParamSpec("alpha", "Регуляризация", "float", 0.0001, 1e-8, 1.0, 0.0001),
            ParamSpec("max_iter", "Максимум итераций", "int", 200, 20, 5000, 20),
        ),
        input_schema="X[N,F] — наблюдения панели",
        output_schema="ожидаемая доходность на инструмент",
        limitations=("Один выброс не должен тянуть прогноз — но и резкий тренд сглаживается",),
        artifact_format="json",
    ),
    AlgorithmSpec(
        algorithm_id="Quantile",
        label="Quantile-регрессия (медиана)",
        family="linear",
        status="available",
        reason=(
            "Оценка условной медианы доходности через квантильную потерю: "
            "устойчивее среднего при тяжёлых хвостах"
        ),
        requires=("sklearn",),
        default_params={"quantile": 0.5, "max_iter": 200, "learning_rate": 0.05},
        task="ranking",
        param_schema=(
            ParamSpec("quantile", "Квантиль", "float", 0.5, 0.05, 0.95, 0.05),
            ParamSpec("max_iter", "Итераций", "int", 200, 10, 2000, 10),
            ParamSpec("learning_rate", "Скорость обучения", "float", 0.05, 0.001, 1.0, 0.001),
        ),
        input_schema="X[N,F] — наблюдения панели",
        output_schema="медианная ожидаемая доходность",
        limitations=(
            "Квантильная потеря допускает нелинейность: это не линейная "
            "регрессия, а бустинг на квантильной потере",
        ),
        artifact_format="json",
    ),
    AlgorithmSpec(
        algorithm_id="RandomForest",
        label="Random Forest (нелинейный ранкер)",
        family="forest",
        status="available",
        reason="Бэггинг деревьев на сырой матрице; не требует optional-extra",
        requires=("sklearn",),
        default_params={"n_estimators": 200, "max_depth": 8, "min_samples_leaf": 20},
        task="ranking",
        param_schema=(
            ParamSpec("n_estimators", "Число деревьев", "int", 200, 20, 2000, 20),
            ParamSpec("max_depth", "Максимальная глубина", "int", 8, 2, 40, 1),
            ParamSpec("min_samples_leaf", "Минимум в листе", "int", 20, 1, 500, 1),
            ParamSpec("max_features", "Доля признаков", "float", 0.5, 0.05, 1.0, 0.05),
        ),
        input_schema="X[N,F] — наблюдения панели",
        output_schema="score на инструмент",
        limitations=("Не ранжирует кросс-секцию напрямую: обучается на доходности",),
        artifact_format="json",
    ),
    AlgorithmSpec(
        algorithm_id="ExtraTrees",
        label="Extra Trees (быстрый лес)",
        family="forest",
        status="available",
        reason="Случайные пороги расщепления: меньше дисперсии на коротких фолдах",
        requires=("sklearn",),
        default_params={"n_estimators": 300, "max_depth": 10, "min_samples_leaf": 10},
        task="ranking",
        param_schema=(
            ParamSpec("n_estimators", "Число деревьев", "int", 300, 20, 2000, 20),
            ParamSpec("max_depth", "Максимальная глубина", "int", 10, 2, 40, 1),
            ParamSpec("min_samples_leaf", "Минимум в листе", "int", 10, 1, 500, 1),
        ),
        input_schema="X[N,F] — наблюдения панели",
        output_schema="score на инструмент",
        artifact_format="json",
    ),
    AlgorithmSpec(
        algorithm_id="HistGradientBoosting",
        label="HistGradientBoosting (sklearn)",
        family="gbdt",
        status="available",
        reason="Гистограммный бустинг из sklearn: работает без optional-extra lightgbm/catboost",
        requires=("sklearn",),
        default_params={
            "max_iter": 300,
            "learning_rate": 0.05,
            "max_depth": 6,
            "min_samples_leaf": 20,
        },
        task="ranking",
        param_schema=(
            ParamSpec("max_iter", "Итераций", "int", 300, 20, 3000, 20),
            ParamSpec("learning_rate", "Скорость обучения", "float", 0.05, 0.001, 1.0, 0.001),
            ParamSpec("max_depth", "Глубина", "int", 6, 2, 20, 1),
            ParamSpec("min_samples_leaf", "Минимум в листе", "int", 20, 1, 500, 1),
            ParamSpec("l2_regularization", "L2", "float", 0.0, 0.0, 10.0, 0.01),
        ),
        input_schema="X[N,F] — наблюдения панели",
        output_schema="score на инструмент",
        limitations=("Без LambdaRank: обучается на доходности, а не на порядке",),
        artifact_format="json",
    ),
    AlgorithmSpec(
        algorithm_id="PPO",
        label="PPO (распределение портфеля)",
        family="rl",
        status="available",
        reason="Gymnasium-среда на общем execution engine + SB3 PPO, риск-проекция после политики",
        requires=("torch", "stable_baselines3", "gymnasium"),
        default_params={"total_timesteps": 32768, "learning_rate": 0.0003, "n_steps": 256, "architecture": "temporal"},
        task="portfolio",
        needs_torch=True,
        param_schema=(
            ParamSpec("architecture", "Архитектура активного PPO", "enum", "temporal",
                      options=("temporal", "attention", "categorical", "hierarchical", "hrm", "hrm_context"), help="Память и эксперты / внимание между акциями"),
            ParamSpec("seeds", "Независимые запуски", "int", 1, 1, 3, 1),
            ParamSpec("device", "Устройство обучения", "enum", "auto", options=("auto", "cpu", "cuda")),
            ParamSpec("total_timesteps", "Решений на фолд и seed", "int", 32768, 256, 1_000_000, 256),
            ParamSpec("learning_rate", "Скорость обучения", "float", 0.0003, 1e-5, 0.01, 1e-5),
            ParamSpec("n_steps", "Rollout, шагов", "int", 256, 16, 8192, 16),
            ParamSpec("gamma", "Дисконт", "float", 0.99, 0.8, 0.9999, 0.001),
            ParamSpec("ent_coef", "Энтропийный бонус", "float", 0.0, 0.0, 0.1, 0.001),
        ),
        input_schema="[A,F] признаки, веса, маска торгуемости, доля cash",
        output_schema="целевые веса A + cash",
        limitations=(
            "Должен пройти end-to-end прогон: обучение → артефакт → inference",
            "Один seed не доказывает устойчивость: нужны несколько прогонов",
        ),
        supports_resume=False,
        artifact_format="sb3-zip",
    ),
    AlgorithmSpec(
        algorithm_id="SAC",
        label="SAC (распределение портфеля)",
        family="rl",
        status="available",
        reason="Тот же execution engine и риск-проекция; off-policy, replay только на train-фолдах",
        requires=("torch", "stable_baselines3", "gymnasium"),
        default_params={"total_timesteps": 32768, "learning_rate": 0.0003, "buffer_size": 100000},
        task="portfolio",
        needs_torch=True,
        param_schema=(
            ParamSpec("device", "Устройство обучения", "enum", "auto", options=("auto", "cpu", "cuda")),
            ParamSpec("total_timesteps", "Решений на фолд и seed", "int", 32768, 256, 1_000_000, 256),
            ParamSpec("learning_rate", "Скорость обучения", "float", 0.0003, 1e-5, 0.01, 1e-5),
            ParamSpec("buffer_size", "Размер replay-буфера", "int", 100_000, 1000, 1_000_000, 1000),
            ParamSpec("learning_starts", "Шагов до обучения", "int", 200, 0, 10_000, 50),
            ParamSpec("tau", "Мягкое обновление целей", "float", 0.005, 0.001, 0.1, 0.001),
            ParamSpec("gamma", "Дисконт", "float", 0.99, 0.8, 0.9999, 0.001),
        ),
        input_schema="[A,F] признаки, веса, маска торгуемости, доля cash",
        output_schema="целевые веса A + cash",
        limitations=(
            "Off-policy обучение не равно offline RL",
            "Replay-буфер не пересекает границы фолдов и не содержит holdout",
        ),
        artifact_format="sb3-zip",
    ),
    AlgorithmSpec(
        algorithm_id="TD3",
        label="TD3 (распределение портфеля)",
        family="rl",
        status="available",
        reason="Детерминированный актор на общем execution engine; target smoothing и delayed update",
        requires=("torch", "stable_baselines3", "gymnasium"),
        default_params={"total_timesteps": 32768, "learning_rate": 0.0003, "policy_delay": 2},
        task="portfolio",
        needs_torch=True,
        param_schema=(
            ParamSpec("device", "Устройство обучения", "enum", "auto", options=("auto", "cpu", "cuda")),
            ParamSpec("total_timesteps", "Решений на фолд и seed", "int", 32768, 256, 1_000_000, 256),
            ParamSpec("learning_rate", "Скорость обучения", "float", 0.0003, 1e-5, 0.01, 1e-5),
            ParamSpec("buffer_size", "Размер replay-буфера", "int", 100_000, 1000, 1_000_000, 1000),
            ParamSpec("policy_delay", "Задержка обновления актора", "int", 2, 1, 8, 1),
            ParamSpec("target_policy_noise", "Шум целевой политики", "float", 0.2, 0.0, 1.0, 0.05),
            ParamSpec("gamma", "Дисконт", "float", 0.99, 0.8, 0.9999, 0.001),
        ),
        input_schema="[A,F] признаки, веса, маска торгуемости, доля cash",
        output_schema="целевые веса A + cash",
        limitations=(
            "Детерминированный актор исследует только за счёт шума",
            "Replay-буфер не пересекает границы фолдов и не содержит holdout",
        ),
        artifact_format="sb3-zip",
    ),
)


# Historical adapters remain importable for reproducibility. Only the product
# admission layer is retired; existing checkpoints and reports are preserved.
RETIRED_ALGORITHMS = {
    "SAC": "Архив: −40,90% на контрольном периоде, оборот 355×",
    "TD3": "Архив: отрицательный контрольный результат, преимущество не доказано",
    "ElasticNet": "Архив: нет сделок в контрольном эксперименте",
    "Huber": "Архив: нет сделок в контрольном эксперименте",
    "Quantile": "Архив: нет сделок в контрольном эксперименте",
    "RandomForest": "Архив: нет сделок в контрольном эксперименте",
    "ExtraTrees": "Архив: нет сделок в контрольном эксперименте",
    "HistGradientBoosting": "Архив: нет сделок в контрольном эксперименте",
}


def require_active_algorithm(algorithm_id: str) -> None:
    from ..errors import ValidationError
    if algorithm_id in RETIRED_ALGORITHMS:
        raise ValidationError(f"{algorithm_id}: {RETIRED_ALGORITHMS[algorithm_id]}", code="algorithm_retired")


def catalog_status(spec: AlgorithmSpec) -> str:
    return "archived" if spec.algorithm_id in RETIRED_ALGORITHMS else spec.status


def catalog_reason(spec: AlgorithmSpec) -> str:
    return RETIRED_ALGORITHMS.get(spec.algorithm_id, spec.reason)


def get_algorithm(algorithm_id: str) -> AlgorithmSpec | None:
    for spec in ALGORITHM_CATALOG:
        if spec.algorithm_id == algorithm_id:
            return spec
    return None


def available_algorithms() -> list[AlgorithmSpec]:
    return [spec for spec in ALGORITHM_CATALOG if catalog_status(spec) == "available"]


def algorithms_by_task(task: str) -> list[AlgorithmSpec]:
    """Models the UI may offer after the user picks a task."""
    return [spec for spec in ALGORITHM_CATALOG if spec.task == task and catalog_status(spec)=="available"]


def dependency_available(module: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(module) is not None


__all__ = [
    "ALGORITHM_CATALOG",
    "AlgorithmSpec",
    "ParamSpec",
    "algorithms_by_task",
    "available_algorithms",
    "dependency_available",
    "get_algorithm",
]
