"""Deterministic baselines: Ridge (NumPy closed form) + rule-based rankers.

The baseline exists to answer "did the fancy model actually beat something
trivial?". All three estimators share the same interface the trainer uses:

    model.fit(matrix, target, indices)
    model.predict(matrix) -> np.ndarray            # score per row
    model.params                                    # JSON-serialisable

Ridge is solved in closed form with an intercept that is **not** penalised; the
target is centred internally so ``alpha`` cannot bias the intercept. Momentum
and MeanReversion are rules: they take a panel of features plus their own window
and return a rank score, with no randomness at all.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol

import numpy as np

from ..errors import ValidationError

BASELINES_IMPL_VERSION = "5"

#: Модели scikit-learn, которые идут в базовой установке (без optional-extra).
#: Значение — семейство в терминах каталога алгоритмов.
SKLEARN_ALGORITHMS: dict[str, str] = {
    "ElasticNet": "linear",
    "Huber": "linear",
    "Quantile": "linear",
    "RandomForest": "forest",
    "ExtraTrees": "forest",
    "HistGradientBoosting": "gbdt",
}


class RankModel(Protocol):
    """Minimal contract shared by every model the trainer can drive."""

    algorithm_id: str

    def fit(self, matrix: np.ndarray, target: np.ndarray, *, indices: Iterable[int]) -> None: ...

    def predict(self, matrix: np.ndarray) -> np.ndarray: ...

    def params(self) -> dict[str, Any]: ...


def _select(matrix: np.ndarray, indices: Iterable[int]) -> np.ndarray:
    rows = np.asarray(tuple(indices), dtype=np.int64)
    if rows.size == 0:
        raise ValidationError(
            "пустая обучающая выборка: проверьте фолды и purge",
            code="empty_training_rows",
        )
    return matrix[rows]


@dataclass(slots=True)
class RidgeModel:
    """Ridge regression with an unpenalised intercept, closed-form solution.

    Solves ``(XᵀX + αI) w = Xᵀy`` on centred data, so the intercept is exactly
    ``mean(y)``. The normal equations are solved with ``np.linalg.solve`` and a
    small ridge on the diagonal; a singular system falls back to ``lstsq``
    rather than raising, but the fallback is recorded in :attr:`diagnostics`.
    """

    alpha: float = 1.0
    intercept: float = 0.0
    weights: np.ndarray | None = None
    feature_ids: tuple[str, ...] = ()
    diagnostics: dict[str, Any] = field(default_factory=dict)
    algorithm_id: str = "Ridge"

    def __post_init__(self) -> None:
        if self.alpha < 0:
            raise ValidationError(
                "alpha должна быть неотрицательной",
                code="invalid_alpha",
                field_errors=[{"field": "alpha", "message": "must be >= 0", "code": "invalid"}],
            )

    def fit(
        self,
        matrix: np.ndarray,
        target: np.ndarray,
        *,
        indices: Iterable[int],
        feature_ids: Iterable[str] | None = None,
        **_: Any,
    ) -> RidgeModel:
        rows = _select(matrix, indices)
        target_rows = np.asarray(target, dtype=np.float64)[np.asarray(tuple(indices), dtype=np.int64)]
        if not np.all(np.isfinite(rows)) or not np.all(np.isfinite(target_rows)):
            raise ValidationError(
                "в обучающей выборке есть NaN/inf: очистите признаки перед обучением",
                code="non_finite_training_data",
            )
        if feature_ids is not None:
            self.feature_ids = tuple(str(item) for item in feature_ids)
        self.intercept = float(target_rows.mean())
        centered = target_rows - self.intercept
        n_features = rows.shape[1]
        gram = rows.T @ rows + self.alpha * np.eye(n_features)
        rhs = rows.T @ centered
        try:
            weights = np.linalg.solve(gram, rhs)
            self.diagnostics["solver"] = "solve"
        except np.linalg.LinAlgError:
            weights, *_ = np.linalg.lstsq(gram, rhs, rcond=None)
            self.diagnostics["solver"] = "lstsq_fallback"
        self.weights = np.asarray(weights, dtype=np.float64)
        predictions = rows @ self.weights + self.intercept
        residual = target_rows - predictions
        ss_res = float(residual @ residual)
        ss_tot = float(centered @ centered)
        self.diagnostics.update(
            {
                "n_train": int(rows.shape[0]),
                "n_features": int(n_features),
                "r2_train": (1.0 - ss_res / ss_tot) if ss_tot > 0 else 0.0,
                "rmse_train": float(np.sqrt(ss_res / max(1, rows.shape[0]))),
                "weight_norm": float(np.linalg.norm(self.weights)),
            }
        )
        return self

    def predict(self, matrix: np.ndarray) -> np.ndarray:
        if self.weights is None:
            raise ValidationError("Ridge не обучен", code="model_not_fitted")
        if matrix.size == 0:
            return np.empty(0, dtype=np.float64)
        return np.asarray(matrix, dtype=np.float64) @ self.weights + self.intercept

    def params(self) -> dict[str, Any]:
        return {
            "algorithm": self.algorithm_id,
            "alpha": float(self.alpha),
            "feature_ids": list(self.feature_ids),
        }

    def checkpoint(self) -> dict[str, Any]:
        """Weights + intercept in a JSON-safe form (exact float round-trip)."""
        if self.weights is None:
            raise ValidationError("Ridge не обучен", code="model_not_fitted")
        return {
            "kind": "linear_weights",
            "intercept": float(self.intercept),
            "weights": [float(value) for value in self.weights],
            "feature_ids": list(self.feature_ids),
            "alpha": float(self.alpha),
            "diagnostics": dict(self.diagnostics),
        }

    @classmethod
    def from_checkpoint(cls, payload: dict[str, Any]) -> RidgeModel:
        model = cls(alpha=float(payload.get("alpha", 1.0)))
        model.intercept = float(payload.get("intercept", 0.0))
        model.weights = np.asarray(payload.get("weights") or (), dtype=np.float64)
        model.feature_ids = tuple(str(item) for item in payload.get("feature_ids") or ())
        model.diagnostics = dict(payload.get("diagnostics") or {})
        if model.weights.size == 0:
            raise ValidationError(
                "checkpoint Ridge не содержит весов",
                code="invalid_checkpoint",
            )
        return model


@dataclass(slots=True)
class MomentumModel:
    """Rank by trailing return: ``score = ret_1`` (or a multi-bar lookback).

    ``lookback`` selects how many bars of the ``ret_1`` feature column are
    accumulated; ``ret_column`` names the feature holding the per-bar log return.
    """

    lookback: int = 1
    ret_column: str = "ret_1"
    column_index: int = -1
    algorithm_id: str = "Momentum"

    def fit(
        self, matrix: np.ndarray, target: np.ndarray, *, indices: Iterable[int], **_: Any
    ) -> MomentumModel:
        _select(matrix, indices)  # validate non-empty train, no fitting needed
        _ = target
        return self

    def predict(self, matrix: np.ndarray) -> np.ndarray:
        if matrix.size == 0:
            return np.empty(0, dtype=np.float64)
        column = self.column_index if self.column_index >= 0 else matrix.shape[1] - 1
        if column >= matrix.shape[1]:
            raise ValidationError(
                f"колонка признака {self.ret_column!r} отсутствует в матрице",
                code="missing_feature_column",
            )
        return np.asarray(matrix[:, column], dtype=np.float64) * float(self.lookback)

    def params(self) -> dict[str, Any]:
        return {
            "algorithm": self.algorithm_id,
            "lookback": int(self.lookback),
            "ret_column": self.ret_column,
            "column_index": int(self.column_index),
        }

    def checkpoint(self) -> dict[str, Any]:
        return {"kind": "rule", "params": self.params()}


@dataclass(slots=True)
class MeanReversionModel:
    """Rank by negative deviation from a moving average (buy the dip).

    ``column_index`` points at a z-score-like feature (Bollinger z, RSI centred).
    The rule negates it, so the highest score is the most oversold instrument.
    """

    lookback: int = 30
    entry_z: float = 1.5
    column_index: int = -1
    algorithm_id: str = "MeanReversion"

    def fit(
        self, matrix: np.ndarray, target: np.ndarray, *, indices: Iterable[int], **_: Any
    ) -> MeanReversionModel:
        _select(matrix, indices)
        _ = target
        if self.entry_z <= 0:
            raise ValidationError(
                "entry_z должна быть положительной",
                code="invalid_entry_z",
            )
        return self

    def predict(self, matrix: np.ndarray) -> np.ndarray:
        if matrix.size == 0:
            return np.empty(0, dtype=np.float64)
        column = self.column_index if self.column_index >= 0 else matrix.shape[1] - 1
        if column >= matrix.shape[1]:
            raise ValidationError(
                "колонка z-score отсутствует в матрице признаков",
                code="missing_feature_column",
            )
        deviation = np.asarray(matrix[:, column], dtype=np.float64)
        score = -deviation / float(self.entry_z)
        return np.clip(score, -3.0, 3.0)

    def params(self) -> dict[str, Any]:
        return {
            "algorithm": self.algorithm_id,
            "lookback": int(self.lookback),
            "entry_z": float(self.entry_z),
        }

    def checkpoint(self) -> dict[str, Any]:
        return {"kind": "rule", "params": self.params()}


@dataclass(slots=True)
class SklearnModel:
    """Адаптер для моделей scikit-learn с тем же контрактом, что у Ridge.

    Один класс на несколько семейств (ElasticNet, Huber, RandomForest,
    ExtraTrees, HistGradientBoosting, QuantileRegressor): все они принимают
    ``fit(X, y)`` и ``predict(X)``, а различия — только в конструкторе. Так
    каталог алгоритмов растёт без копирования пайплайна обучения.

    Лес и бустинг из sklearn не требуют optional-extra: они уже в базовой
    установке, в отличие от LightGBM/CatBoost.
    """

    algorithm_id: str
    family: str = "linear"
    hyperparams: dict[str, Any] = field(default_factory=dict)
    estimator: Any = None
    feature_ids: tuple[str, ...] = ()
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def fit(
        self,
        matrix: np.ndarray,
        target: np.ndarray,
        *,
        indices: Iterable[int],
        feature_ids: Iterable[str] | None = None,
        **_: Any,
    ) -> SklearnModel:
        rows_index = np.asarray(tuple(indices), dtype=np.int64)
        x = _select(matrix, rows_index)
        y = np.asarray(target, dtype=np.float64)[rows_index]
        if not np.all(np.isfinite(x)) or not np.all(np.isfinite(y)):
            raise ValidationError(
                "в обучающей выборке есть NaN/inf: очистите признаки перед обучением",
                code="non_finite_training_data",
            )
        if feature_ids is not None:
            self.feature_ids = tuple(str(item) for item in feature_ids)
        self.estimator = _build_sklearn(self.algorithm_id, self.hyperparams)
        self.estimator.fit(x, y)
        predictions = np.asarray(self.estimator.predict(x), dtype=np.float64)
        residual = y - predictions
        ss_res = float(residual @ residual)
        centred = y - float(y.mean())
        ss_tot = float(centred @ centred)
        self.diagnostics = {
            "n_train": int(x.shape[0]),
            "n_features": int(x.shape[1]),
            "r2_train": (1.0 - ss_res / ss_tot) if ss_tot > 0 else 0.0,
            "rmse_train": float(np.sqrt(ss_res / max(1, x.shape[0]))),
            "family": self.family,
        }
        return self

    def predict(self, matrix: np.ndarray) -> np.ndarray:
        if self.estimator is None:
            raise ValidationError(
                f"{self.algorithm_id} не обучен", code="model_not_fitted"
            )
        if matrix.size == 0:
            return np.empty(0, dtype=np.float64)
        return np.asarray(self.estimator.predict(np.asarray(matrix, dtype=np.float64)),
                          dtype=np.float64).reshape(-1)

    def params(self) -> dict[str, Any]:
        return {
            "algorithm": self.algorithm_id,
            "family": self.family,
            **{key: value for key, value in self.hyperparams.items()},
            "feature_ids": list(self.feature_ids),
        }

    def checkpoint(self) -> dict[str, Any]:
        # Деревья и линейные коэффициенты не сериализуются в общий JSON-чекпоинт:
        # повторный запуск переобучает модель. Так же, как у GBDT, это заявлено
        # явно, а не выдаётся за точное восстановление.
        payload: dict[str, Any] = {
            "kind": "warm_restart",
            "algorithm": self.algorithm_id,
            "params": self.params(),
            "feature_ids": list(self.feature_ids),
            "diagnostics": dict(self.diagnostics),
            "note": "Модель переобучается при повторном запуске: точное восстановление не заявляется",
        }
        coefficients = getattr(self.estimator, "coef_", None)
        if coefficients is not None:
            flat = np.asarray(coefficients, dtype=np.float64).reshape(-1)
            if flat.size <= 512:
                payload["kind"] = "linear_weights"
                payload["weights"] = [float(value) for value in flat]
                intercept = getattr(self.estimator, "intercept_", 0.0)
                payload["intercept"] = float(np.asarray(intercept).reshape(-1)[0])
        return payload

    @classmethod
    def from_checkpoint(cls, payload: dict[str, Any]) -> SklearnModel:
        model = cls(
            algorithm_id=str(payload.get("algorithm") or "ElasticNet"),
            family=str(payload.get("family") or "linear"),
            hyperparams=dict(payload.get("params") or {}),
        )
        model.feature_ids = tuple(str(item) for item in payload.get("feature_ids") or ())
        model.diagnostics = dict(payload.get("diagnostics") or {})
        weights = payload.get("weights")
        if payload.get("kind") == "linear_weights" and weights:
            model.estimator = _LinearFromWeights(
                weights=np.asarray(weights, dtype=np.float64),
                intercept=float(payload.get("intercept") or 0.0),
            )
        return model


class _LinearFromWeights:
    """Линейная модель, восстановленная из чекпоинта (без повторного обучения)."""

    def __init__(self, *, weights: np.ndarray, intercept: float) -> None:
        self.weights = weights
        self.intercept = intercept
        self.coef_ = weights
        self.intercept_ = intercept

    def predict(self, matrix: np.ndarray) -> np.ndarray:
        return np.asarray(matrix, dtype=np.float64) @ self.weights + self.intercept


def _build_sklearn(algorithm_id: str, params: dict[str, Any]) -> Any:
    """Конструктор модели по идентификатору; параметры уже проверены схемой."""
    from sklearn.ensemble import (  # noqa: PLC0415 - ленивый импорт
        ExtraTreesRegressor,
        HistGradientBoostingRegressor,
        RandomForestRegressor,
    )
    from sklearn.linear_model import ElasticNet, HuberRegressor

    if algorithm_id == "ElasticNet":
        return ElasticNet(
            alpha=float(params.get("alpha", 0.001)),
            l1_ratio=float(params.get("l1_ratio", 0.5)),
            max_iter=int(params.get("max_iter", 5000)),
            random_state=int(params.get("random_state", 42)),
        )
    if algorithm_id == "Huber":
        return HuberRegressor(
            epsilon=float(params.get("epsilon", 1.35)),
            alpha=float(params.get("alpha", 0.0001)),
            max_iter=int(params.get("max_iter", 200)),
        )
    if algorithm_id == "Quantile":
        # ``QuantileRegressor(solver="highs")`` is a linear program: on a
        # 700k-row panel it ran for over an hour at 100% CPU without finishing,
        # so the model was advertised as available and effectively unusable.
        # HistGradientBoosting with the quantile loss solves the *same*
        # objective (predict the q-th conditional quantile) in seconds and
        # handles non-linearity, which a linear program cannot.
        return HistGradientBoostingRegressor(
            loss="quantile",
            quantile=float(params.get("quantile", 0.5)),
            max_iter=int(params.get("max_iter", 200)),
            learning_rate=float(params.get("learning_rate", 0.05)),
            max_depth=int(params.get("max_depth", 6)),
            min_samples_leaf=int(params.get("min_samples_leaf", 20)),
            random_state=int(params.get("random_state", 42)),
        )
    if algorithm_id == "RandomForest":
        return RandomForestRegressor(
            n_estimators=int(params.get("n_estimators", 200)),
            max_depth=int(params.get("max_depth", 8)),
            min_samples_leaf=int(params.get("min_samples_leaf", 20)),
            max_features=float(params.get("max_features", 0.5)),
            n_jobs=1,
            random_state=int(params.get("random_state", 42)),
        )
    if algorithm_id == "ExtraTrees":
        return ExtraTreesRegressor(
            n_estimators=int(params.get("n_estimators", 300)),
            max_depth=int(params.get("max_depth", 10)),
            min_samples_leaf=int(params.get("min_samples_leaf", 10)),
            max_features=float(params.get("max_features", 0.5)),
            n_jobs=1,
            random_state=int(params.get("random_state", 42)),
        )
    if algorithm_id == "HistGradientBoosting":
        return HistGradientBoostingRegressor(
            max_iter=int(params.get("max_iter", 300)),
            learning_rate=float(params.get("learning_rate", 0.05)),
            max_depth=int(params.get("max_depth", 6)),
            min_samples_leaf=int(params.get("min_samples_leaf", 20)),
            l2_regularization=float(params.get("l2_regularization", 0.0)),
            random_state=int(params.get("random_state", 42)),
        )
    raise ValidationError(
        f"нет конструктора sklearn для алгоритма {algorithm_id!r}",
        code="algorithm_not_implemented",
        field_errors=[{"field": "algorithm", "message": algorithm_id, "code": "not_supported"}],
    )


def build_baseline(algorithm_id: str, params: dict[str, Any] | None = None) -> RankModel:
    """Construct a deterministic baseline; unknown ids raise structurally."""
    merged = dict(params or {})
    if algorithm_id == "Ridge":
        return RidgeModel(alpha=float(merged.get("alpha", 1.0)))
    if algorithm_id == "Momentum":
        return MomentumModel(
            lookback=int(merged.get("lookback", 1)),
            ret_column=str(merged.get("ret_column", "ret_1")),
            column_index=int(merged.get("column_index", -1)),
        )
    if algorithm_id == "MeanReversion":
        return MeanReversionModel(
            lookback=int(merged.get("lookback", 30)),
            entry_z=float(merged.get("entry_z", 1.5)),
            column_index=int(merged.get("column_index", -1)),
        )
    if algorithm_id in SKLEARN_ALGORITHMS:
        return SklearnModel(
            algorithm_id=algorithm_id,
            family=SKLEARN_ALGORITHMS[algorithm_id],
            hyperparams=merged,
        )
    raise ValidationError(
        f"нет реализации baseline для алгоритма {algorithm_id!r}",
        code="algorithm_not_implemented",
        field_errors=[
            {
                "field": "algorithm",
                "message": (
                    "baseline поддерживает Ridge/Momentum/MeanReversion и "
                    f"{sorted(SKLEARN_ALGORITHMS)}, получено {algorithm_id}"
                ),
                "code": "not_supported",
            }
        ],
    )


def rank_scores(scores: np.ndarray) -> np.ndarray:
    """Cross-sectional percentile rank in ``[0, 1]``; ties get the average rank."""
    if scores.size == 0:
        return np.empty(0, dtype=np.float64)
    if scores.size == 1:
        return np.ones(1)
    _, inverse, counts = np.unique(scores, return_inverse=True, return_counts=True)
    mid = np.cumsum(counts) - (counts + 1) / 2
    return mid[inverse] / (scores.size - 1)



def spearman(prediction: np.ndarray, target: np.ndarray) -> float:
    """Rank correlation between scores and realised returns (0.0 if undefined)."""
    if prediction.size < 2 or target.size < 2:
        return 0.0
    if float(np.nanstd(prediction)) == 0.0 or float(np.nanstd(target)) == 0.0:
        return 0.0
    left = rank_scores(np.asarray(prediction, dtype=np.float64))
    right = rank_scores(np.asarray(target, dtype=np.float64))
    return float(np.corrcoef(left, right)[0, 1])


__all__ = [
    "BASELINES_IMPL_VERSION",
    "SKLEARN_ALGORITHMS",
    "MeanReversionModel",
    "MomentumModel",
    "RankModel",
    "RidgeModel",
    "SklearnModel",
    "build_baseline",
    "rank_scores",
    "spearman",
]
