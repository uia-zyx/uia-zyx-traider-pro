"""Chronological walk-forward folds with purge and embargo.

Rules enforced here:

* folds are **chronological only** — no shuffled K-fold anywhere;
* a train sample is dropped when its label window would end after the fold
  boundary (``PurgeRule.train_cannot_use``), so no train label ever overlaps
  validation;
* an embargo additionally drops the last samples of train;
* :func:`assert_no_leakage` re-derives the invariant from the fold's own data
  and raises if it fails, so a regression cannot silently pass;
* point-in-time universe membership is resolved per cutoff, never per fold
  majority.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Sequence

import numpy as np

from ..causality import PurgeRule
from ..errors import ValidationError
from ..timeutil import from_iso, to_iso


@dataclass(frozen=True, slots=True)
class Sample:
    """One observation's identity in time.

    ``decision_at`` is when the features became known; ``label_end`` is when the
    forward return is realised. Both are needed for a correct purge.
    """

    index: int
    instrument_id: str
    decision_at: datetime
    label_end: datetime


@dataclass(slots=True)
class Fold:
    fold_index: int
    train_indices: np.ndarray
    validation_indices: np.ndarray
    test_indices: np.ndarray = field(default_factory=lambda: np.empty(0, dtype=np.int64))
    train_start: datetime | None = None
    train_end: datetime | None = None
    validation_start: datetime | None = None
    validation_end: datetime | None = None
    purged: int = 0
    embargoed: int = 0
    universe: tuple[str, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def n_train(self) -> int:
        return int(self.train_indices.size)

    @property
    def n_validation(self) -> int:
        return int(self.validation_indices.size)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fold": self.fold_index,
            "train_size": self.n_train,
            "validation_size": self.n_validation,
            "test_size": int(self.test_indices.size),
            "train_start": to_iso(self.train_start),
            "train_end": to_iso(self.train_end),
            "validation_start": to_iso(self.validation_start),
            "validation_end": to_iso(self.validation_end),
            "purged": self.purged,
            "embargoed": self.embargoed,
            "universe": list(self.universe),
            "detail": dict(self.detail),
        }


@dataclass(frozen=True, slots=True)
class FoldSet:
    folds: tuple[Fold, ...]
    test_indices: np.ndarray
    purge: PurgeRule
    n_samples: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_samples": self.n_samples,
            "n_folds": len(self.folds),
            "purge_horizon_minutes": self.purge.horizon.total_seconds() / 60.0,
            "embargo_minutes": self.purge.embargo.total_seconds() / 60.0,
            "test_size": int(self.test_indices.size),
            "folds": [fold.to_dict() for fold in self.folds],
        }


def _samples_from_timestamps(
    timestamps: Sequence[datetime],
    purge: PurgeRule,
    *,
    instruments: Sequence[str] | None = None,
) -> list[Sample]:
    samples: list[Sample] = []
    for index, moment in enumerate(timestamps):
        if moment.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware UTC")
        instrument = instruments[index] if instruments is not None else ""
        samples.append(
            Sample(
                index=index,
                instrument_id=instrument,
                decision_at=moment,
                label_end=purge.label_end(moment),
            )
        )
    return samples


def _samples_from_frame(frame: Any, purge: PurgeRule) -> list[Sample]:
    """Build samples from a Polars frame carrying ``ts``/``label_available_at``."""
    columns = set(frame.columns)
    if "ts" not in columns:
        raise ValidationError(
            "в кадре нет колонки ts: невозможно построить хронологические фолды",
            code="missing_timestamp",
            field_errors=[{"field": "ts", "message": "missing", "code": "missing"}],
        )
    has_label_end = "label_available_at" in columns
    rows = frame.select(
        [pl_expr for pl_expr in (["ts", "label_available_at"] if has_label_end else ["ts"])]
    ).to_dicts()
    instruments = frame["instrument_id"].to_list() if "instrument_id" in columns else None
    samples: list[Sample] = []
    for index, row in enumerate(rows):
        decision_at = row["ts"]
        if not isinstance(decision_at, datetime):
            decision_at = from_iso(str(decision_at))
        label_end = purge.label_end(decision_at)
        if has_label_end and row.get("label_available_at") is not None:
            raw = row["label_available_at"]
            explicit = from_iso(str(raw)) if not isinstance(raw, datetime) else raw
            # The realised label time is authoritative when it is later.
            if explicit > label_end:
                label_end = explicit
        samples.append(
            Sample(
                index=index,
                instrument_id=instruments[index] if instruments else "",
                decision_at=decision_at,
                label_end=label_end,
            )
        )
    return samples


def _moment_groups(samples: Sequence[Sample]) -> list[list[Sample]]:
    """Group sorted samples by decision moment; a group is never split.

    A cross-sectional panel has several rows per timestamp. Splitting the *rows*
    put one moment's instruments into train and another batch into validation —
    the model then learned from the very names it was scored on, and the same
    moment appeared on both sides of the boundary (audit P01). Windows are
    therefore built from whole moments.
    """
    groups: list[list[Sample]] = []
    for sample in samples:
        if groups and groups[-1][0].decision_at == sample.decision_at:
            groups[-1].append(sample)
        else:
            groups.append([sample])
    return groups


def make_folds(
    data: Any,
    n_folds: int = 4,
    *,
    purge: PurgeRule | None = None,
    embargo: timedelta | None = None,
    test_fraction: float = 0.2,
) -> FoldSet:
    """Build chronological folds with a held-out test tail.

    ``data`` may be a sequence of decision timestamps, an integer sample count
    (spaced one minute apart), or a Polars frame with ``ts`` and an optional
    ``label_available_at``.

    Split boundaries are placed **between decision moments**, never inside one:
    every instrument observed at the same timestamp lands in exactly one window
    (train, validation or test).
    """
    rule = purge or PurgeRule.from_minutes(30)
    if embargo is not None:
        rule = PurgeRule(horizon=rule.horizon, embargo=embargo)
    if n_folds < 1:
        raise ValidationError(
            "число фолдов должно быть не меньше 1",
            code="invalid_fold_count",
            field_errors=[{"field": "n_folds", "message": "must be >= 1", "code": "invalid"}],
        )
    if not 0.0 <= test_fraction < 1.0:
        raise ValidationError(
            "доля отложенной выборки должна быть в [0, 1)",
            code="invalid_test_fraction",
            field_errors=[{"field": "test_fraction", "message": "0..1", "code": "invalid"}],
        )

    if isinstance(data, int):
        base = datetime(2024, 1, 1, 7, 0, tzinfo=_utc())
        timestamps = [base + timedelta(minutes=index) for index in range(data)]
        samples = _samples_from_timestamps(timestamps, rule)
    elif hasattr(data, "columns"):
        samples = _samples_from_frame(data, rule)
    else:
        samples = _samples_from_timestamps(list(data), rule)

    total = len(samples)
    if total < (n_folds + 1) * 2:
        raise ValidationError(
            f"недостаточно наблюдений для {n_folds} фолдов: {total}",
            code="insufficient_samples",
            field_errors=[
                {"field": "dataset", "message": f"{total} rows", "code": "insufficient"}
            ],
        )
    ordered = sorted(samples, key=lambda sample: (sample.decision_at, sample.index))
    moments = _moment_groups(ordered)
    total = len(samples)
    n_moments = len(moments)
    # A held-out tail must be expressible as a whole number of moments; a
    # fraction that rounds to zero moments still leaves the last moment out so
    # the "test" window is never a copy of the validation window.
    test_moments = int(n_moments * test_fraction)
    if test_fraction > 0 and test_moments == 0 and n_moments > 2:
        test_moments = 1
    fit_moments = moments[: n_moments - test_moments]
    test_pool = [sample for group in moments[n_moments - test_moments :] for sample in group]
    test_indices = np.array([sample.index for sample in test_pool], dtype=np.int64)

    folds: list[Fold] = []
    block = max(1, len(fit_moments) // (n_folds + 1))
    for fold_index in range(n_folds):
        train_groups = fit_moments[: block * (fold_index + 1)]
        validation_groups = fit_moments[
            block * (fold_index + 1) : block * (fold_index + 2)
            if fold_index + 1 < n_folds
            else len(fit_moments)
        ]
        if not validation_groups:
            continue
        train_block = [sample for group in train_groups for sample in group]
        validation_block = [sample for group in validation_groups for sample in group]
        validation_start = validation_groups[0][0].decision_at
        kept: list[Sample] = []
        purged = 0
        embargoed = 0
        for sample in train_block:
            if rule.train_cannot_use(sample.decision_at, fold_end=validation_start):
                purged += 1
                continue
            if sample.label_end + rule.embargo > validation_start:
                embargoed += 1
                continue
            kept.append(sample)
        if not kept:
            # A purge horizon that eats the whole train block is a configuration
            # error, not an empty fold to be skipped silently.
            raise ValidationError(
                f"фолд {fold_index}: обучающая выборка пуста после purge/embargo",
                code="empty_train_fold",
                details={
                    "fold": fold_index,
                    "train_block": len(train_block),
                    "purged": purged,
                    "embargoed": embargoed,
                    "purge_minutes": rule.horizon.total_seconds() / 60.0,
                },
            )
        # A validation label that only becomes known inside the held-out tail
        # would let selection depend on future data, exactly like a purged train
        # label. Such a row is removed from validation, never from the test.
        if test_pool:
            test_start = test_pool[0].decision_at
            validation_block = [
                sample
                for sample in validation_block
                if sample.label_end + rule.embargo <= test_start
            ]
        if not validation_block:
            raise ValidationError(
                f"фолд {fold_index}: validation пуста после отсечения меток, "
                "переходящих в отложенную выборку",
                code="empty_validation_fold",
                details={
                    "fold": fold_index,
                    "purge_minutes": rule.horizon.total_seconds() / 60.0,
                },
            )
        folds.append(
            Fold(
                fold_index=fold_index,
                train_indices=np.array([sample.index for sample in kept], dtype=np.int64),
                validation_indices=np.array(
                    [sample.index for sample in validation_block], dtype=np.int64
                ),
                test_indices=np.array(
                    [sample.index for sample in test_pool], dtype=np.int64
                ),
                train_start=kept[0].decision_at if kept else None,
                train_end=kept[-1].decision_at if kept else None,
                validation_start=validation_start,
                validation_end=validation_block[-1].decision_at,
                purged=purged,
                embargoed=embargoed,
                detail={
                    "train_block": len(train_block),
                    "validation_block": len(validation_block),
                    "train_moments": len(train_groups),
                    "validation_moments": len(validation_groups),
                    "purge_horizon_minutes": rule.horizon.total_seconds() / 60.0,
                    "grouped_by": "decision_moment",
                },
            )
        )
    if not folds:
        raise ValidationError(
            "не удалось построить ни одного фолда: слишком короткий ряд",
            code="no_folds",
        )
    for fold in folds:
        assert_no_leakage(fold, purge=rule)
        assert_indices_disjoint(fold)
    return FoldSet(folds=tuple(folds), test_indices=test_indices, purge=rule, n_samples=total)


def assert_no_leakage(fold: Fold, *, purge: PurgeRule | None = None) -> None:
    """Raise when train label windows overlap validation."""
    if fold.n_train == 0:
        raise ValidationError(
            f"фолд {fold.fold_index}: обучающая выборка пуста после purge/embargo",
            code="empty_train_fold",
            details={"fold": fold.fold_index},
        )
    if fold.train_end is None or fold.validation_start is None:
        return
    if fold.train_end >= fold.validation_start:
        raise ValidationError(
            f"фолд {fold.fold_index}: train заканчивается не раньше validation",
            code="fold_leakage",
            details={
                "fold": fold.fold_index,
                "train_end": to_iso(fold.train_end),
                "validation_start": to_iso(fold.validation_start),
            },
        )
    if purge is not None:
        required = purge.label_end(fold.train_end) + purge.embargo
        if required > fold.validation_start:
            raise ValidationError(
                f"фолд {fold.fold_index}: метка обучающего примера перекрывает validation",
                code="fold_leakage_purge",
                details={
                    "fold": fold.fold_index,
                    "required_train_end": to_iso(required),
                    "validation_start": to_iso(fold.validation_start),
                },
            )


def assert_indices_disjoint(fold: Fold) -> None:
    """Train/validation/test index sets must not intersect."""
    train = set(int(value) for value in fold.train_indices)
    validation = set(int(value) for value in fold.validation_indices)
    test = set(int(value) for value in fold.test_indices)
    overlap = (train & validation) | (train & test) | (validation & test)
    if overlap:
        raise ValidationError(
            f"фолд {fold.fold_index}: пересечение индексов {sorted(overlap)[:10]}",
            code="fold_index_overlap",
            details={"fold": fold.fold_index, "overlap": sorted(overlap)[:50]},
        )


def point_in_time_universe(
    membership: dict[str, tuple[str, ...]] | list[dict[str, Any]],
    cutoff: datetime,
) -> tuple[str, ...]:
    """Resolve universe membership known at ``cutoff``.

    ``membership`` maps an ISO timestamp to the instruments listed at that
    moment; the newest snapshot not later than ``cutoff`` wins. Nothing from a
    later snapshot is ever used, which is the whole point of PIT selection.
    """
    if isinstance(membership, list):
        snapshot_map: dict[datetime, tuple[str, ...]] = {}
        for entry in membership:
            moment = entry.get("as_of")
            if moment is None:
                continue
            parsed = from_iso(moment) if not isinstance(moment, datetime) else moment
            snapshot_map[parsed] = tuple(str(item) for item in entry.get("members") or ())
    else:
        snapshot_map = {
            (from_iso(moment) if isinstance(moment, str) else moment): tuple(values)
            for moment, values in membership.items()
        }
    eligible = [moment for moment in snapshot_map if moment <= cutoff]
    if not eligible:
        return ()
    return snapshot_map[max(eligible)]


def attach_universe(folds: Sequence[Fold], membership: Any) -> list[Fold]:
    """Attach the PIT universe to each fold, keyed on its validation start."""
    result: list[Fold] = []
    for fold in folds:
        cutoff = fold.validation_start
        members = point_in_time_universe(membership, cutoff) if cutoff is not None else ()
        fold.universe = members
        result.append(fold)
    return result


def _utc():
    from datetime import UTC

    return UTC


__all__ = [
    "Fold",
    "FoldSet",
    "Sample",
    "assert_indices_disjoint",
    "assert_no_leakage",
    "attach_universe",
    "make_folds",
    "point_in_time_universe",
]
