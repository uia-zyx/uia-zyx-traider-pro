"""Is a measured edge distinguishable from noise after the full round trip?

The screener picked, for every instrument, the best of four strategies on the
validation window and then ranked those same numbers. That is a selection on the
very statistic being reported: the winner of a four-way race looks better than
its true edge, and a small sample of trades makes the difference between
"+0.09% per trade" and "+0.00%" indistinguishable.

The plan (§5, §2 of the agent prompt) asks for a *lower* bound of the gross edge
computed on independent blocks of consecutive sessions, compared with the cost of
the full round trip plus a preset buffer, and for the answer "Недостаточно
данных" when the blocks are too few to conclude anything.

This module computes that bound. It is deliberately conservative:

* blocks are **consecutive sessions**, not individual trades, because trades
  inside one day share the same market move and are not independent;
* the bound is the one-sided 10 % quantile of the block mean (90 % lower
  confidence bound), obtained by resampling blocks with a fixed seed;
* fewer than ``MIN_BLOCKS`` blocks yields ``status="insufficient"`` — never a
  number invented from two days;
* the comparison is against the **cost of a round trip** included in the metric
  already, plus the preset's buffer, so an instrument cannot be admitted by
  counting the same cost twice or by ignoring it.

Nothing here predicts profit. It answers one narrow question: "given the trades we
have, is the mean result larger than what costs and noise can explain?"
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Sequence

EDGE_IMPL_VERSION = "1"

#: Blocks needed before a lower bound is meaningful at all.
MIN_BLOCKS = 20
#: One-sided quantile: the 10 % worst resampled means bound the conclusion.
LOWER_QUANTILE = 0.10
#: Resamples of the block mean; fixed so the verdict is reproducible.
RESAMPLES = 2000
DEFAULT_SEED = 20261216


@dataclass(frozen=True, slots=True)
class EdgeAssessment:
    """The lower bound of the gross edge and what it is compared against."""

    status: str  # sufficient | insufficient | negative
    lower_bound_bps: float | None
    mean_bps: float | None
    blocks: int
    trades: int
    cost_bps: float
    buffer_bps: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "impl_version": EDGE_IMPL_VERSION,
            "status": self.status,
            "lower_bound_bps": (
                None if self.lower_bound_bps is None else round(self.lower_bound_bps, 4)
            ),
            "mean_bps": None if self.mean_bps is None else round(self.mean_bps, 4),
            "blocks": int(self.blocks),
            "trades": int(self.trades),
            "cost_bps": round(float(self.cost_bps), 4),
            "buffer_bps": round(float(self.buffer_bps), 4),
            "required_bps": round(float(self.cost_bps) + float(self.buffer_bps), 4),
            "reason": self.reason,
        }


def _session_key(value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    return text[:10]


def block_by_session(trades: Sequence[Any]) -> dict[str, list[float]]:
    """Group trade net returns (in bps) by the session of their entry."""
    buckets: dict[str, list[float]] = {}
    for trade in trades:
        payload = trade if isinstance(trade, Mapping) else getattr(trade, "__dict__", {})
        if not payload:
            payload = {
                "entry_ts": getattr(trade, "entry_ts", None),
                "net_return": getattr(trade, "net_return", None),
            }
        entry = payload.get("entry_ts") or payload.get("signal_ts") or payload.get("ts")
        net = payload.get("net_return")
        if entry is None or net is None:
            continue
        try:
            value = float(net) * 10_000.0
        except (TypeError, ValueError):
            continue
        if value != value or abs(value) == float("inf"):
            continue
        buckets.setdefault(_session_key(entry), []).append(value)
    return buckets


def assess_edge(
    trades: Iterable[Any],
    *,
    cost_bps: float,
    buffer_bps: float,
    min_blocks: int = MIN_BLOCKS,
    seed: int = DEFAULT_SEED,
    resamples: int = RESAMPLES,
) -> EdgeAssessment:
    """Lower confidence bound of the mean per-trade edge, in basis points.

    ``cost_bps`` is the round-trip cost already applied inside each trade's
    ``net_return``; it is reported so a reader can see what the gross edge had to
    clear. The bound is compared with ``cost_bps + buffer_bps`` only to *label*
    the result — the caller decides admission.
    """
    materialized = list(trades or [])
    blocks = block_by_session(materialized)
    count = len(blocks)
    if not materialized:
        return EdgeAssessment(
            status="insufficient",
            lower_bound_bps=None,
            mean_bps=None,
            blocks=0,
            trades=0,
            cost_bps=float(cost_bps),
            buffer_bps=float(buffer_bps),
            reason="Нет завершённых сделок: оценивать нечего",
        )
    if count < int(min_blocks):
        return EdgeAssessment(
            status="insufficient",
            lower_bound_bps=None,
            mean_bps=None,
            blocks=count,
            trades=len(materialized),
            cost_bps=float(cost_bps),
            buffer_bps=float(buffer_bps),
            reason=(
                f"Недостаточно данных: {count} независимых сессий, "
                f"нужно минимум {int(min_blocks)} — вывод невозможен"
            ),
        )

    # One number per session keeps the resampling at the level of independent
    # units; mixing trade counts per day would weight a busy session more.
    per_session = [sum(values) / len(values) for values in blocks.values() if values]
    mean = sum(per_session) / len(per_session)
    rng = random.Random(int(seed))
    means: list[float] = []
    n = len(per_session)
    for _ in range(max(200, int(resamples))):
        total = 0.0
        for _index in range(n):
            total += per_session[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    position = min(len(means) - 1, max(0, int(round(LOWER_QUANTILE * (len(means) - 1)))))
    lower = means[position]
    required = float(cost_bps) + float(buffer_bps)
    if not math.isfinite(lower):
        return EdgeAssessment(
            status="insufficient",
            lower_bound_bps=None,
            mean_bps=mean,
            blocks=count,
            trades=len(materialized),
            cost_bps=float(cost_bps),
            buffer_bps=float(buffer_bps),
            reason="Нижняя граница не определена: в данных есть нечисловые значения",
        )
    status = "sufficient" if lower > required else "negative"
    reason = (
        f"Нижняя граница {lower:+.1f} б.п. выше требуемых {required:.1f} б.п. "
        f"(издержки {cost_bps:.1f} + буфер {buffer_bps:.1f})"
        if status == "sufficient"
        else (
            f"Нижняя граница {lower:+.1f} б.п. не покрывает {required:.1f} б.п. "
            f"полного цикла: преимущество не доказано"
        )
    )
    return EdgeAssessment(
        status=status,
        lower_bound_bps=lower,
        mean_bps=mean,
        blocks=count,
        trades=len(materialized),
        cost_bps=float(cost_bps),
        buffer_bps=float(buffer_bps),
        reason=reason,
    )


__all__ = [
    "DEFAULT_SEED",
    "EDGE_IMPL_VERSION",
    "LOWER_QUANTILE",
    "MIN_BLOCKS",
    "RESAMPLES",
    "EdgeAssessment",
    "assess_edge",
    "block_by_session",
]
