"""LightGBM / CatBoost adapters for cross-sectional ranking.

Both libraries are imported **lazily inside the fit function** so the product
starts and reports a structured 503 (``dependency_missing``) when the optional
``ml`` extra is not installed, instead of crashing at import time.

Ranking objective: the trainer hands over a panel where each timestamp holds the
cross-sectional target. We train on the *ranks* within each timestamp using
LightGBM's ``lambdarank``-style pair formulation via a ranker, or — when the
ranker API is unavailable — on plain regression against the centred target,
which is documented in :attr:`diagnostics` so the result is never mislabelled.
Determinism: fixed ``seed``, ``deterministic=True`` for LightGBM, single thread
by default, and no subsampling.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

import numpy as np

from ..errors import ProviderUnavailableError, ValidationError
from .registry import dependency_available

GBDT_IMPL_VERSION = "3"


def require_dependency(module: str, *, algorithm_id: str) -> None:
    """Raise the structured 503 the API contract expects for a missing extra."""
    if dependency_available(module):
        return
    raise ProviderUnavailableError(
        f"Алгоритм {algorithm_id} недоступен: не установлен пакет {module}. "
        f"Установите optional-extra: pip install 'traider-pro[ml]'",
        code="dependency_missing",
        details={
            "algorithm": algorithm_id,
            "missing": module,
            "extra": "ml",
            "install": f"pip install {module}",
        },
    )


@dataclass(slots=True)
class BoostingModel:
    """Shared shape for the two GBDT adapters."""

    algorithm_id: str
    params: dict[str, Any] = field(default_factory=dict)
    booster: Any = None
    feature_ids: tuple[str, ...] = ()
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def predict(self, matrix: np.ndarray) -> np.ndarray:
        if self.booster is None:
            raise ValidationError(
                f"{self.algorithm_id} не обучен",
                code="model_not_fitted",
            )
        if matrix.size == 0:
            return np.empty(0, dtype=np.float64)
        matrix = np.ascontiguousarray(matrix, dtype=np.float32)
        if self.algorithm_id == "LightGBM":
            return np.asarray(self.booster.predict(matrix), dtype=np.float64)
        return np.asarray(self.booster.predict(matrix), dtype=np.float64).reshape(-1)

    def model_params(self) -> dict[str, Any]:
        return {"algorithm": self.algorithm_id, **self.params, "feature_ids": list(self.feature_ids)}

    def checkpoint(self) -> dict[str, Any]:
        """GBDT trees are not JSON; store a reference plus a warm-restart marker."""
        path = ""
        if self.booster is not None and self.algorithm_id == "LightGBM":
            with _suppress_error():
                path = self.booster.booster_.model_to_string() or ""
        elif self.booster is not None and self.algorithm_id == "CatBoost":
            with _suppress_error():
                path = "catboost://in-memory"
        return {
            "kind": "warm_restart",
            "algorithm": self.algorithm_id,
            "params": dict(self.params),
            "feature_ids": list(self.feature_ids),
            "serialized_length": len(path),
            "diagnostics": dict(self.diagnostics),
            "note": (
                "Деревья не сериализуются в JSON-чекпоинт: повторный запуск "
                "переобучает модель (warm_restart), точное восстановление не заявляется"
            ),
        }


class _suppress_error:  # noqa: N801 - tiny context manager
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc_info: Any) -> bool:
        return True


def _group_sizes(matrix: np.ndarray, groups: np.ndarray | None) -> list[int]:
    if groups is None:
        return [int(matrix.shape[0])]
    sizes: list[int] = []
    current = groups[0]
    count = 0
    for value in groups:
        if value == current:
            count += 1
        else:
            sizes.append(count)
            current = value
            count = 1
    sizes.append(count)
    return sizes


def fit_lightgbm(
    matrix: np.ndarray,
    target: np.ndarray,
    *,
    indices: Iterable[int],
    params: dict[str, Any] | None = None,
    groups: np.ndarray | None = None,
    feature_ids: Iterable[str] = (),
    seed: int = 42,
    objective: str = "rank",
) -> BoostingModel:
    """Train a deterministic LightGBM ranker on the train rows."""
    require_dependency("lightgbm", algorithm_id="LightGBM")
    import lightgbm as lgb  # noqa: PLC0415 - lazy by design

    rows = np.asarray(tuple(indices), dtype=np.int64)
    if rows.size == 0:
        raise ValidationError("пустая обучающая выборка", code="empty_training_rows")
    x = np.ascontiguousarray(matrix[rows], dtype=np.float32)
    y = np.asarray(target, dtype=np.float64)[rows]
    if not np.all(np.isfinite(x)) or not np.all(np.isfinite(y)):
        raise ValidationError(
            "в обучающей выборке есть NaN/inf",
            code="non_finite_training_data",
        )
    merged = {
        "objective": "lambdarank" if objective == "rank" and groups is not None else "regression",
        "n_estimators": 200,
        "learning_rate": 0.05,
        "num_leaves": 31,
        "min_child_samples": 20,
        "subsample": 1.0,
        "colsample_bytree": 1.0,
        "deterministic": True,
        "force_col_wise": True,
        "n_jobs": 1,
        "random_state": int(seed),
        "verbose": -1,
    }
    merged.update(params or {})
    model = BoostingModel(
        algorithm_id="LightGBM",
        params={key: value for key, value in merged.items() if key != "verbose"},
        feature_ids=tuple(str(item) for item in feature_ids),
    )
    if merged["objective"] == "lambdarank":
        group_sizes = _group_sizes(x, np.asarray(groups)[rows] if groups is not None else None)
        # lambdarank needs relevance labels as small non-negative integers.
        ranked = _rank_relevance(y)
        model.booster = lgb.LGBMRanker(**merged)
        model.booster.fit(x, ranked, group=group_sizes)
        model.diagnostics["objective"] = "lambdarank"
    else:
        model.booster = lgb.LGBMRegressor(**merged)
        model.booster.fit(x, y)
        model.diagnostics["objective"] = "regression"
        model.diagnostics["ranking_note"] = (
            "Группы не переданы: обучение на регрессию к центрированной доходности"
        )
    model.diagnostics.update(
        {
            "n_train": int(x.shape[0]),
            "n_features": int(x.shape[1]),
            "seed": int(seed),
            "library_version": str(getattr(lgb, "__version__", "unknown")),
        }
    )
    return model


def fit_catboost(
    matrix: np.ndarray,
    target: np.ndarray,
    *,
    indices: Iterable[int],
    params: dict[str, Any] | None = None,
    groups: np.ndarray | None = None,
    feature_ids: Iterable[str] = (),
    seed: int = 42,
    objective: str = "rank",
) -> BoostingModel:
    """Train a deterministic CatBoost ranker (``YetiRank``) or regressor."""
    require_dependency("catboost", algorithm_id="CatBoost")
    from catboost import CatBoost, CatBoostRegressor  # noqa: PLC0415 - lazy by design

    rows = np.asarray(tuple(indices), dtype=np.int64)
    if rows.size == 0:
        raise ValidationError("пустая обучающая выборка", code="empty_training_rows")
    x = np.ascontiguousarray(matrix[rows], dtype=np.float32)
    y = np.asarray(target, dtype=np.float64)[rows]
    if not np.all(np.isfinite(x)) or not np.all(np.isfinite(y)):
        raise ValidationError(
            "в обучающей выборке есть NaN/inf",
            code="non_finite_training_data",
        )
    merged = {
        "iterations": 300,
        "learning_rate": 0.05,
        "depth": 6,
        "random_seed": int(seed),
        "thread_count": 1,
        "verbose": False,
        "allow_writing_files": False,
    }
    merged.update(params or {})
    model = BoostingModel(
        algorithm_id="CatBoost",
        params={key: value for key, value in merged.items() if key not in {"verbose", "allow_writing_files"}},
        feature_ids=tuple(str(item) for item in feature_ids),
    )
    if objective == "rank" and groups is not None:
        group_sizes = _group_sizes(x, np.asarray(groups)[rows])
        model.booster = CatBoost({"loss_function": "YetiRank", **merged})
        model.booster.fit(x, _rank_relevance(y), group_id=_expand_groups(group_sizes))
        model.diagnostics["objective"] = "YetiRank"
    else:
        model.booster = CatBoostRegressor(loss_function="RMSE", **merged)
        model.booster.fit(x, y)
        model.diagnostics["objective"] = "RMSE"
        model.diagnostics["ranking_note"] = (
            "Группы не переданы: обучение на регрессию к центрированной доходности"
        )
    model.diagnostics.update(
        {
            "n_train": int(x.shape[0]),
            "n_features": int(x.shape[1]),
            "seed": int(seed),
        }
    )
    return model


def _rank_relevance(values: np.ndarray) -> np.ndarray:
    """Map continuous targets to ``0..4`` integer relevance buckets."""
    if values.size == 0:
        return values.astype(np.int32)
    ranks = np.argsort(np.argsort(values, kind="stable"), kind="stable")
    buckets = np.floor(ranks / max(1, values.size) * 5).astype(np.int32)
    return np.clip(buckets, 0, 4)


def _expand_groups(sizes: list[int]) -> np.ndarray:
    groups: list[int] = []
    for index, size in enumerate(sizes):
        groups.extend([index] * size)
    return np.asarray(groups, dtype=np.int64)


def fit_gbdt(
    algorithm_id: str,
    matrix: np.ndarray,
    target: np.ndarray,
    *,
    indices: Iterable[int],
    params: dict[str, Any] | None = None,
    groups: np.ndarray | None = None,
    feature_ids: Iterable[str] = (),
    seed: int = 42,
) -> BoostingModel:
    """Dispatch to the adapter for ``algorithm_id``."""
    if algorithm_id == "LightGBM":
        return fit_lightgbm(
            matrix,
            target,
            indices=indices,
            params=params,
            groups=groups,
            feature_ids=feature_ids,
            seed=seed,
        )
    if algorithm_id == "CatBoost":
        return fit_catboost(
            matrix,
            target,
            indices=indices,
            params=params,
            groups=groups,
            feature_ids=feature_ids,
            seed=seed,
        )
    raise ValidationError(
        f"{algorithm_id} не является GBDT-адаптером",
        code="algorithm_not_gbdt",
        field_errors=[{"field": "algorithm", "message": algorithm_id, "code": "not_supported"}],
    )


def group_ids_from_frame(frame: Any, column: str = "ts") -> np.ndarray:
    """Contiguous group ids per timestamp, for cross-sectional ranking."""
    if column not in frame.columns:
        return np.zeros(frame.height, dtype=np.int64)
    values = frame[column].to_list()
    ids: list[int] = []
    current: Any = None
    index = -1
    for value in values:
        if index < 0 or value != current:
            index += 1
            current = value
        ids.append(index)
    return np.asarray(ids, dtype=np.int64)


def dependency_report() -> dict[str, Any]:
    """Availability of the optional ML extras, for preflight and the catalog."""
    return {
        "lightgbm": dependency_available("lightgbm"),
        "catboost": dependency_available("catboost"),
        "optuna": dependency_available("optuna"),
        "torch": dependency_available("torch"),
        "stable_baselines3": dependency_available("stable_baselines3"),
        "gymnasium": dependency_available("gymnasium"),
    }


__all__ = [
    "GBDT_IMPL_VERSION",
    "BoostingModel",
    "dependency_report",
    "fit_catboost",
    "fit_gbdt",
    "fit_lightgbm",
    "group_ids_from_frame",
    "require_dependency",
]
