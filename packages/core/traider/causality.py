"""Causal guard primitives.

Every research artifact — bars, features, labels, universes — records when it
*became known* (``available_at``) as well as the event time. These helpers make
the "no future data" rule executable instead of documentary.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .errors import ValidationError
from .timeutil import from_iso, to_iso, utc_now


@dataclass(frozen=True, slots=True)
class Cutoff:
    """A point in time at which a decision is allowed to be made."""

    decision_at: datetime

    def __post_init__(self) -> None:
        if self.decision_at.tzinfo is None:
            raise ValueError("decision_at must be timezone-aware UTC")

    @classmethod
    def parse(cls, value: str) -> Cutoff:
        return cls(from_iso(value))

    @property
    def iso(self) -> str:
        return to_iso(self.decision_at)  # type: ignore[return-value]

    def allows(self, available_at: str | datetime | None) -> bool:
        """``True`` when the datum was knowable at decision time."""
        if available_at is None:
            return False
        moment = from_iso(available_at) if isinstance(available_at, str) else available_at
        if moment.tzinfo is None:
            raise ValueError("available_at must be timezone-aware")
        return moment <= self.decision_at

    def require(self, available_at: str | datetime | None, *, what: str = "data") -> None:
        if not self.allows(available_at):
            raise ValidationError(
                f"{what} was not available at the decision cutoff",
                code="future_leak",
                status_code=422,
                details={"decision_at": self.iso, "available_at": str(available_at), "what": what},
            )


@dataclass(frozen=True, slots=True)
class PurgeRule:
    """Purge a label whose horizon extends past the fold boundary.

    ``embargo`` additionally drops samples right after the train/test boundary
    so that overlapping label windows cannot straddle it.
    """

    horizon: timedelta
    embargo: timedelta = timedelta(0)

    @classmethod
    def from_minutes(cls, horizon_minutes: int, *, embargo_minutes: int = 0) -> PurgeRule:
        if horizon_minutes <= 0:
            raise ValueError("horizon must be positive")
        if embargo_minutes < 0:
            raise ValueError("embargo must not be negative")
        return cls(timedelta(minutes=horizon_minutes), timedelta(minutes=embargo_minutes))

    def label_end(self, decision_at: datetime) -> datetime:
        return decision_at + self.horizon

    def train_cannot_use(self, decision_at: datetime, *, fold_end: datetime) -> bool:
        return self.label_end(decision_at) + self.embargo > fold_end


@dataclass(frozen=True, slots=True)
class LookaheadReport:
    checked: int
    violations: int
    examples: tuple[dict[str, str], ...] = ()

    @property
    def ok(self) -> bool:
        return self.violations == 0


def assert_available(
    rows: list[dict[str, str]], *, cutoff: Cutoff, field: str = "available_at"
) -> LookaheadReport:
    """Bulk check used by tests and the causality report endpoint."""
    violations: list[dict[str, str]] = []
    for index, row in enumerate(rows):
        if not cutoff.allows(row.get(field)):
            violations.append(
                {
                    "row": str(index),
                    "decision_at": cutoff.iso,
                    "available_at": str(row.get(field)),
                }
            )
    return LookaheadReport(
        checked=len(rows),
        violations=len(violations),
        examples=tuple(violations[:5]),
    )


def now_iso() -> str:
    return to_iso(utc_now())  # type: ignore[return-value]
