"""Deterministic screener scoring.

Score definition (spec §5)::

    score = 0.35 * rank(net_expectancy)
          + 0.25 * rank(stability)
          + 0.20 * rank(liquidity)
          + 0.20 * rank(inverse_drawdown)

Rules enforced here
-------------------
* the four components are **percentile ranks in ``[0, 1]``** computed on the
  ranking set; comparing raw expectancy across instruments with different price
  scales would be meaningless, so ranks are the only comparable unit;
* weights are configurable but are fitted/selected **only on train+validation**
  data (:func:`select_weights` refuses to look at the test split);
* the result of a run is deterministic: the same rows and weights always produce
  the same scores and the same order, with ``instrument_id`` as the final
  tie-break so pagination stays stable;
* every row carries a human-readable Russian ``selection_reason`` so the UI never
  has to invent one.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Sequence

#: Split names, in chronological order.
SPLIT_TRAIN = "train"
SPLIT_VALIDATION = "validation"
SPLIT_TEST = "test"
SPLITS: tuple[str, ...] = (SPLIT_TRAIN, SPLIT_VALIDATION, SPLIT_TEST)

#: Splits that may influence any fitted/selected parameter.
FITTABLE_SPLITS: tuple[str, ...] = (SPLIT_TRAIN, SPLIT_VALIDATION)

COMPONENT_NAMES: tuple[str, ...] = (
    "net_expectancy",
    "stability",
    "liquidity",
    "inverse_drawdown",
)


@dataclass(frozen=True, slots=True)
class ScoringWeights:
    """Weight set for the four score components."""

    net_expectancy: float = 0.35
    stability: float = 0.25
    liquidity: float = 0.20
    inverse_drawdown: float = 0.20

    def __post_init__(self) -> None:
        for name in COMPONENT_NAMES:
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ValueError(f"weight {name} must be a number")
            if not math.isfinite(float(value)) or float(value) < 0:
                raise ValueError(f"weight {name} must be a finite non-negative number")
        total = self.total
        if total <= 0:
            raise ValueError("at least one weight must be positive")
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"weights must sum to 1.0, got {total!r}")

    @property
    def total(self) -> float:
        return float(
            self.net_expectancy + self.stability + self.liquidity + self.inverse_drawdown
        )

    def as_dict(self) -> dict[str, float]:
        return {name: float(getattr(self, name)) for name in COMPONENT_NAMES}

    @classmethod
    def uniform(cls) -> ScoringWeights:
        return cls(0.25, 0.25, 0.25, 0.25)

    @classmethod
    def from_mapping(cls, mapping: dict[str, Any] | None) -> ScoringWeights:
        if not mapping:
            return cls()
        payload = {name: float(mapping.get(name, getattr(cls(), name))) for name in COMPONENT_NAMES}
        return cls(**payload)


@dataclass(frozen=True, slots=True)
class ScoringParams:
    """Which metric feeds which component, and how missing values are handled."""

    min_trades: int = 5
    max_drawdown_floor: float = 1e-4
    #: Liquidity must be the **market's** turnover, never the strategy's own
    #: notional: the audit found the component reading the traded volume the
    #: strategy produced, which rewarded a strategy simply for trading a lot.
    liquidity_metric: str = "market_turnover"
    penalize_missing: float = 0.0
    weights: ScoringWeights = field(default_factory=ScoringWeights)


def component_value(row: dict[str, Any], component: str, params: ScoringParams | None = None) -> float:
    """Raw (un-ranked) value of one score component for one row."""
    cfg = params or ScoringParams()
    if component == "net_expectancy":
        return _finite(row.get("net_expectancy"))
    if component == "stability":
        return _finite(row.get("share_positive_windows", row.get("stability")))
    if component == "liquidity":
        return _finite(row.get(cfg.liquidity_metric, row.get("liquidity")))
    if component == "inverse_drawdown":
        drawdown = abs(_finite(row.get("max_drawdown")))
        return 1.0 / max(drawdown, cfg.max_drawdown_floor)
    raise ValueError(f"unknown score component {component!r}")


def rank_values(values: Sequence[float]) -> list[float]:
    """Percentile rank of each value in ``[0, 1]`` (ties share the mean rank)."""
    count = len(values)
    if count == 0:
        return []
    if count == 1:
        return [0.5]
    ordered = sorted(range(count), key=lambda index: (values[index], index))
    ranks = [0.0] * count
    position = 0
    while position < count:
        end = position
        while end + 1 < count and values[ordered[end + 1]] == values[ordered[position]]:
            end += 1
        average = (position + end) / 2.0
        for offset in range(position, end + 1):
            ranks[ordered[offset]] = average
        position = end + 1
    return [rank / (count - 1) for rank in ranks]


def score_rows(
    rows: Iterable[dict[str, Any]],
    weights: ScoringWeights | None = None,
    params: ScoringParams | None = None,
) -> list[dict[str, Any]]:
    """Attach ``score``, ``score_components`` and ``selection_reason`` to each row.

    ``rows`` must already be restricted to the ranking set (the engine passes
    train+validation only; the test split is scored with frozen weights but never
    used to choose them).
    """
    cfg = params or ScoringParams()
    weight_set = weights or cfg.weights
    materialized = [dict(row) for row in rows]
    if not materialized:
        return []

    ranked: dict[str, list[float]] = {}
    for component in COMPONENT_NAMES:
        raw = [component_value(row, component, cfg) for row in materialized]
        ranked[component] = rank_values(raw)

    thresholds = {
        "net_expectancy": _median([component_value(row, "net_expectancy", cfg) for row in materialized]),
        "stability": _median([component_value(row, "stability", cfg) for row in materialized]),
        "liquidity": _median([component_value(row, "liquidity", cfg) for row in materialized]),
        "inverse_drawdown": _median(
            [component_value(row, "inverse_drawdown", cfg) for row in materialized]
        ),
    }

    scored: list[dict[str, Any]] = []
    for index, row in enumerate(materialized):
        components = {component: ranked[component][index] for component in COMPONENT_NAMES}
        raw_score = sum(
            getattr(weight_set, component) * components[component] for component in COMPONENT_NAMES
        )
        trade_count = int(row.get("trade_count") or 0)
        if trade_count < cfg.min_trades:
            raw_score *= cfg.penalize_missing
        enriched = dict(row)
        enriched["score"] = round(max(0.0, min(1.0, raw_score)), 6)
        enriched["score_components"] = {key: round(value, 6) for key, value in components.items()}
        enriched["weights"] = weight_set.as_dict()
        enriched["selection_reason"] = selection_reason(
            row, components=components, weights=weight_set, thresholds=thresholds, params=cfg
        )
        scored.append(enriched)

    scored.sort(
        key=lambda item: (
            -float(item["score"]),
            -_finite(item.get("net_expectancy")),
            str(item.get("instrument_id", "")),
        )
    )
    for rank, item in enumerate(scored, start=1):
        item["rank"] = rank
    return scored


def select_weights(
    candidates: Sequence[ScoringWeights],
    *,
    train_rows: Sequence[dict[str, Any]],
    validation_rows: Sequence[dict[str, Any]],
    positions: int,
    params: ScoringParams | None = None,
) -> tuple[ScoringWeights, dict[str, Any]]:
    """Pick the weight set with the best *validation* outcome.

    Only ``train`` and ``validation`` rows are accepted; the returned report
    records that the test split was not consulted, so the choice can be audited.
    An empty candidate list or empty data falls back to the spec defaults.
    """
    cfg = params or ScoringParams()
    if not candidates:
        return ScoringWeights(), {"selected": "default", "candidates": 0, "reason": "нет кандидатов"}
    if not validation_rows:
        return ScoringWeights(), {
            "selected": "default",
            "candidates": len(candidates),
            "reason": "нет валидационных окон: веса взяты по умолчанию",
        }

    best: tuple[float, ScoringWeights, dict[str, Any]] | None = None
    for weights in candidates:
        scored = score_rows(validation_rows, weights, cfg)
        top = scored[: max(1, positions)]
        if not top:
            continue
        expected = sum(_finite(item.get("net_expectancy")) for item in top) / len(top)
        drawdown = max(abs(_finite(item.get("max_drawdown"))) for item in top)
        trade_counts = [_finite(item.get("trade_count")) for item in top]
        trades_ok = sum(1 for value in trade_counts if value >= cfg.min_trades) / len(top)
        objective = expected * trades_ok - 0.1 * drawdown
        report = {
            "validation_expectancy": expected,
            "validation_drawdown": drawdown,
            "validation_trades_ok": trades_ok,
            "objective": objective,
        }
        if best is None or objective > best[0] + 1e-12:
            best = (objective, weights, report)

    if best is None:  # pragma: no cover - candidates were non-empty
        return ScoringWeights(), {"selected": "default", "candidates": len(candidates)}

    _, weights, report = best
    return weights, {
        "selected": "fitted",
        "candidates": len(candidates),
        "weights": weights.as_dict(),
        "fitted_on": list(FITTABLE_SPLITS),
        "test_used": False,
        "train_rows": len(train_rows),
        "validation_rows": len(validation_rows),
        **report,
    }


def candidate_weights(step: float = 0.05) -> list[ScoringWeights]:
    """Deterministic grid of weight sets explored during selection.

    The grid keeps ``net_expectancy`` dominant (it is the only component tied to
    realised PnL) while allowing the other three to trade places. It is small on
    purpose: a large search over weights is just another way to overfit.
    """
    candidates = [ScoringWeights()]
    base = [0.35, 0.25, 0.20, 0.20]
    for shift_index in (0, 1, 2, 3):
        for delta in (-step * 2, -step, step, step * 2):
            values = list(base)
            donor = [index for index in range(4) if index != shift_index]
            if values[donor[0]] + delta <= 0:
                continue
            values[shift_index] = round(values[shift_index] - delta, 10)
            values[donor[0]] = round(values[donor[0]] + delta, 10)
            total = sum(values)
            if total <= 0 or any(value <= 0 for value in values):
                continue
            normalized = [round(value / total, 10) for value in values]
            # Re-absorb the rounding residue into the first weight so the sum is
            # exactly 1.0 and the dataclass validation cannot reject it.
            residue = round(1.0 - sum(normalized), 10)
            normalized[0] = round(normalized[0] + residue, 10)
            try:
                candidates.append(ScoringWeights(*normalized))
            except ValueError:
                continue
    unique: dict[tuple[float, ...], ScoringWeights] = {}
    for item in candidates:
        unique.setdefault(tuple(item.as_dict()[name] for name in COMPONENT_NAMES), item)
    return list(unique.values())


def selection_reason(
    row: dict[str, Any],
    *,
    components: dict[str, float],
    weights: ScoringWeights,
    thresholds: dict[str, float],
    params: ScoringParams | None = None,
) -> str:
    """Human-readable Russian explanation of why a row was ranked where it is."""
    cfg = params or ScoringParams()
    parts: list[str] = []

    expectancy = _finite(row.get("net_expectancy"))
    if expectancy > 0:
        parts.append(f"чистая доходность сделки {expectancy * 100:+.2f}%")
    else:
        parts.append(f"чистая доходность сделки {expectancy * 100:+.2f}% (не покрывает издержки)")

    stability = _finite(row.get("share_positive_windows", row.get("stability")))
    if stability > thresholds.get("stability", 0.0):
        parts.append(f"стабильность выше медианы ({stability * 100:.0f}% окон в плюсе)")
    else:
        parts.append(f"стабильность ниже медианы ({stability * 100:.0f}% окон в плюсе)")

    drawdown = abs(_finite(row.get("max_drawdown")))
    if _finite(row.get("liquidity")) >= thresholds.get("liquidity", 0.0):
        parts.append("ликвидность не ниже медианы набора")
    else:
        parts.append("ликвидность ниже медианы набора")
    parts.append(f"максимальная просадка {drawdown * 100:.2f}%")

    trades = int(row.get("trade_count") or 0)
    if trades < cfg.min_trades:
        parts.append(f"мало сделок ({trades} < {cfg.min_trades}): рейтинг снижен")
    else:
        parts.append(f"сделок: {trades}")

    horizon = row.get("horizon_min")
    if horizon:
        parts.append(f"горизонт {horizon} мин")
    strategy = row.get("strategy")
    if strategy:
        parts.append(f"правило «{_strategy_label(str(strategy))}»")

    uncertainty = _finite(row.get("uncertainty"))
    if uncertainty > 0:
        parts.append(f"неопределённость ±{uncertainty * 100:.2f}%")

    return "; ".join(parts) + "."


def weights_report(weights: ScoringWeights) -> dict[str, Any]:
    return {
        "weights": weights.as_dict(),
        "sum": round(weights.total, 10),
        "spec": "0.35*rank(net_expectancy)+0.25*rank(stability)+0.20*rank(liquidity)"
        "+0.20*rank(inverse_drawdown)",
    }


def _strategy_label(strategy: str) -> str:
    return {
        "breakout": "пробой диапазона",
        "momentum": "моментум",
        "mean_reversion": "возврат к среднему",
        "vwap_reversion": "возврат к VWAP",
    }.get(strategy, strategy)


def _finite(value: Any) -> float:
    if value is None:
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    count = len(ordered)
    middle = count // 2
    return ordered[middle] if count % 2 else 0.5 * (ordered[middle - 1] + ordered[middle])


def weights_as_dict(weights: ScoringWeights | None = None) -> dict[str, float]:
    return asdict(weights or ScoringWeights())


__all__ = [
    "COMPONENT_NAMES",
    "FITTABLE_SPLITS",
    "SPLITS",
    "SPLIT_TEST",
    "SPLIT_TRAIN",
    "SPLIT_VALIDATION",
    "ScoringParams",
    "ScoringWeights",
    "candidate_weights",
    "component_value",
    "rank_values",
    "score_rows",
    "select_weights",
    "selection_reason",
    "weights_as_dict",
    "weights_report",
]
