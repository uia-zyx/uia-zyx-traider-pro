"""Fold-local scalers whose provenance is auditable.

A scaler is fitted on the **train indices of exactly one fold** and its fit
policy is written into the artifact cache alongside the train indices. That
makes the "never fit on validation" rule checkable after the fact:

    row = cache.get(CacheKey(level="scaler", fold="3", ...))
    assert_fit_on_train(row)          # raises on a non-train or empty fit set

Leakage is prevented structurally: :meth:`StandardScaler.fit` requires explicit
indices, and :func:`fit_for_fold` is the only helper the trainer uses, so there
is no code path that fits on the whole matrix.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable

import numpy as np

from ..cache import CacheKey, get_artifact_cache
from ..errors import ValidationError

SCALER_IMPL_VERSION = "3"
FIT_POLICIES: tuple[str, ...] = ("train_only", "train_blocked", "all_rows")


@dataclass(slots=True)
class ScalerState:
    """Fitted statistics plus the exact rows they were computed from."""

    kind: str
    center: np.ndarray
    scale: np.ndarray
    feature_ids: tuple[str, ...]
    train_indices: tuple[int, ...]
    fold: str
    fit_policy: str = "train_only"
    n_samples: int = 0
    parameters: dict[str, Any] = field(default_factory=dict)

    @property
    def digest(self) -> str:
        material = json.dumps(
            {
                "kind": self.kind,
                "center": [round(float(value), 12) for value in self.center],
                "scale": [round(float(value), 12) for value in self.scale],
                "features": list(self.feature_ids),
                "train_indices": list(self.train_indices)[:64],
                "n_train": len(self.train_indices),
                "fold": self.fold,
                "policy": self.fit_policy,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "center": [float(value) for value in self.center],
            "scale": [float(value) for value in self.scale],
            "feature_ids": list(self.feature_ids),
            "train_indices": list(self.train_indices),
            "fold": self.fold,
            "fit_policy": self.fit_policy,
            "n_samples": self.n_samples,
            "parameters": dict(self.parameters),
            "scaler_id": self.digest,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ScalerState:
        return cls(
            kind=str(payload["kind"]),
            center=np.asarray(payload["center"], dtype=np.float64),
            scale=np.asarray(payload["scale"], dtype=np.float64),
            feature_ids=tuple(str(item) for item in payload.get("feature_ids") or ()),
            train_indices=tuple(int(item) for item in payload.get("train_indices") or ()),
            fold=str(payload.get("fold") or ""),
            fit_policy=str(payload.get("fit_policy") or "train_only"),
            n_samples=int(payload.get("n_samples") or 0),
            parameters=dict(payload.get("parameters") or {}),
        )

    def transform(self, matrix: np.ndarray) -> np.ndarray:
        if matrix.size == 0:
            return matrix
        return (matrix - self.center) / self.scale

    def inverse_transform(self, matrix: np.ndarray) -> np.ndarray:
        return matrix * self.scale + self.center


class _BaseScaler:
    kind = "base"

    def __init__(
        self,
        *,
        feature_ids: Iterable[str],
        fold: str = "",
        fit_policy: str = "train_only",
    ) -> None:
        self.feature_ids = tuple(str(item) for item in feature_ids)
        self.fold = fold
        self.fit_policy = fit_policy
        if fit_policy not in FIT_POLICIES:
            raise ValidationError(
                f"неизвестная политика обучения scaler: {fit_policy!r}",
                code="invalid_fit_policy",
                field_errors=[{"field": "fit_policy", "message": fit_policy, "code": "unknown"}],
            )
        self.state: ScalerState | None = None

    # -- contract ---------------------------------------------------------
    def fit(self, matrix: np.ndarray, *, train_indices: Iterable[int]) -> ScalerState:
        indices = tuple(int(value) for value in train_indices)
        if self.fit_policy == "all_rows":
            raise ValidationError(
                "обучение scaler на всех строках запрещено: это утечка валидации",
                code="scaler_fit_on_all_rows",
                field_errors=[
                    {"field": "fit_policy", "message": "train_only is required", "code": "forbidden"}
                ],
            )
        if not indices:
            raise ValidationError(
                "не переданы индексы обучающей выборки для scaler",
                code="scaler_missing_train_indices",
                field_errors=[
                    {"field": "train_indices", "message": "empty", "code": "required"}
                ],
            )
        if matrix.ndim != 2:
            raise ValidationError(
                "матрица признаков должна быть двумерной",
                code="invalid_feature_matrix",
            )
        rows = matrix[np.asarray(indices, dtype=np.int64)]
        if rows.size == 0:
            raise ValidationError(
                "выборка для scaler пуста после фильтрации индексов",
                code="scaler_empty_fit_set",
            )
        center, scale = self._statistics(rows)
        self.state = ScalerState(
            kind=self.kind,
            center=center,
            scale=scale,
            feature_ids=self.feature_ids,
            train_indices=indices,
            fold=self.fold,
            fit_policy=self.fit_policy,
            n_samples=int(rows.shape[0]),
            parameters=self._parameters(),
        )
        return self.state

    def _statistics(self, rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        raise NotImplementedError

    def _parameters(self) -> dict[str, Any]:
        return {}

    def transform(self, matrix: np.ndarray) -> np.ndarray:
        if self.state is None:
            raise ValidationError(
                "scaler не обучен: сначала вызовите fit на индексах train",
                code="scaler_not_fitted",
            )
        return self.state.transform(matrix)

    def inverse_transform(self, matrix: np.ndarray) -> np.ndarray:
        if self.state is None:
            raise ValidationError("scaler не обучен", code="scaler_not_fitted")
        return self.state.inverse_transform(matrix)


class StandardScaler(_BaseScaler):
    """Zero-mean / unit-variance scaling (ddof=0, guarded against zero variance)."""

    kind = "standard"

    def _statistics(self, rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        center = np.nanmean(rows, axis=0)
        spread = np.nanstd(rows, axis=0, ddof=0)
        return center, np.where(spread > 0, spread, 1.0)


class RobustScaler(_BaseScaler):
    """Median / IQR scaling: insensitive to bar-outlier spikes."""

    kind = "robust"

    def _statistics(self, rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        center = np.nanmedian(rows, axis=0)
        q1 = np.nanpercentile(rows, 25, axis=0)
        q3 = np.nanpercentile(rows, 75, axis=0)
        spread = q3 - q1
        fallback = np.nanstd(rows, axis=0, ddof=0)
        spread = np.where(spread > 0, spread, np.where(fallback > 0, fallback, 1.0))
        return center, spread

    def _parameters(self) -> dict[str, Any]:
        return {"quantile_range": [25.0, 75.0]}


SCALER_KINDS: dict[str, type[_BaseScaler]] = {
    "standard": StandardScaler,
    "robust": RobustScaler,
}


def build_scaler(kind: str, *, feature_ids: Iterable[str], fold: str = "") -> _BaseScaler:
    cls = SCALER_KINDS.get(kind)
    if cls is None:
        raise ValidationError(
            f"неизвестный тип нормализации: {kind!r}",
            code="unknown_scaler",
            field_errors=[
                {"field": "normalization", "message": f"допустимо: {sorted(SCALER_KINDS)}", "code": "unknown"}
            ],
        )
    return cls(feature_ids=feature_ids, fold=fold)


def scaler_cache_key(
    *,
    dataset_hash: str,
    graph_hash: str,
    fold: str,
    kind: str,
    feature_ids: Iterable[str],
) -> CacheKey:
    return CacheKey(
        dataset_hash=dataset_hash,
        level="scaler",
        graph_hash=graph_hash,
        fold=fold,
        impl_version=SCALER_IMPL_VERSION,
        extra=(
            ("kind", "scaler"),
            ("scaler", kind),
            ("features", ",".join(sorted(str(item) for item in feature_ids))),
        ),
    )


def fit_for_fold(
    *,
    matrix: np.ndarray,
    train_indices: Iterable[int],
    feature_ids: Iterable[str],
    fold: str,
    kind: str = "standard",
    dataset_hash: str = "",
    graph_hash: str = "",
    persist: bool = True,
) -> ScalerState:
    """Fit a scaler on train rows only and persist its provenance."""
    scaler = build_scaler(kind, feature_ids=feature_ids, fold=fold)
    state = scaler.fit(matrix, train_indices=train_indices)
    if persist and dataset_hash:
        key = scaler_cache_key(
            dataset_hash=dataset_hash,
            graph_hash=graph_hash,
            fold=fold,
            kind=kind,
            feature_ids=feature_ids,
        )
        get_artifact_cache().put_json(key, state.to_dict(), dtype="float64")
    return state


def assert_fit_on_train(
    cache_row: dict[str, Any] | None,
    *,
    train_indices: Iterable[int] | None = None,
) -> ScalerState:
    """Audit a persisted scaler: it must record a train-only fit.

    Accepts the cache metadata row (``cache_row["path"]``) or an already built
    scaler dict. Raises :class:`ValidationError` when the artefact was fitted on
    anything but explicit train indices.
    """
    if cache_row is None:
        raise ValidationError(
            "артефакт scaler не найден в кэше",
            code="scaler_artifact_missing",
        )
    payload = cache_row
    if "path" in cache_row and "kind" not in cache_row:
        from pathlib import Path

        path = Path(cache_row["path"])
        if not path.exists():
            raise ValidationError(
                "файл артефакта scaler отсутствует",
                code="scaler_artifact_missing",
            )
        payload = json.loads(path.read_text(encoding="utf-8"))
    if "center" not in payload:
        raise ValidationError(
            "артефакт scaler не содержит статистик: повторите обучение",
            code="scaler_artifact_invalid",
        )
    state = ScalerState.from_dict(payload)
    if state.fit_policy != "train_only":
        raise ValidationError(
            f"scaler обучен не на train: политика {state.fit_policy!r}",
            code="scaler_not_fit_on_train",
            details={"fit_policy": state.fit_policy, "fold": state.fold},
        )
    if not state.train_indices:
        raise ValidationError(
            "scaler не записал индексы обучающей выборки",
            code="scaler_missing_train_indices",
        )
    if train_indices is not None:
        expected = set(int(value) for value in train_indices)
        actual = set(state.train_indices)
        if not actual.issubset(expected):
            raise ValidationError(
                "scaler обучен на индексах, которых нет в train фолда",
                code="scaler_saw_validation_rows",
                details={
                    "unexpected": sorted(actual - expected)[:20],
                    "fold": state.fold,
                },
            )
    return state


def vocabulary_statistics(matrix: np.ndarray, indices: Iterable[int]) -> dict[str, Any]:
    """Diagnostics for the preflight: how wide is the training sample."""
    rows = matrix[np.asarray(tuple(indices), dtype=np.int64)] if matrix.size else matrix
    if rows.size == 0:
        return {"n_samples": 0, "min": [], "max": []}
    return {
        "n_samples": int(rows.shape[0]),
        "min": [float(value) for value in np.nanmin(rows, axis=0)],
        "max": [float(value) for value in np.nanmax(rows, axis=0)],
    }


__all__ = [
    "FIT_POLICIES",
    "SCALER_IMPL_VERSION",
    "SCALER_KINDS",
    "RobustScaler",
    "ScalerState",
    "StandardScaler",
    "assert_fit_on_train",
    "build_scaler",
    "fit_for_fold",
    "scaler_cache_key",
    "vocabulary_statistics",
]
