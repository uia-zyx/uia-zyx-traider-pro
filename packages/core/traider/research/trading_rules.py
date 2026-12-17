"""Trading rules that sit between a signal and an order — one implementation.

The audit found the RL environment paying a commission on *every* bar while the
benchmarks traded only on decision bars, and no rule anywhere limiting revisit
frequency, holding time or daily turnover. A policy that rebalances at the
highest possible frequency is mechanically guaranteed to lose to a buy-and-hold
baseline on the same data, whatever it learned.

This module owns those constraints so that the trainer, the RL environment, the
replay and the paper executor cannot disagree about them:

* **``rebalance_bars``** — a new target set is only considered every *n*-th bar;
* **``min_hold_bars``** — a position cannot be *increased* before it has been
  held for *n* bars, while a **reduction or exit is always allowed** (a
  protective action must never be delayed by a turnover rule);
* **``min_weight_band``** — a change smaller than the band is not worth its own
  commission and is skipped, except for mandatory exits;
* **``turnover_daily_cap``** — the notional traded inside one session is capped
  as a fraction of the session's starting NAV, and the budget resets on a new
  session. A blocked increase does not block a decrease.

The gate is deliberately *stateless about money*: it decides which weight
changes may be attempted, and the execution engine still resolves lots, cash,
participation and fees. Two places computing "is this trade allowed" was the
original defect.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

import numpy as np

TRADING_RULES_VERSION = "1"

#: Weight change below this is treated as noise and skipped.
DEFAULT_BAND = 0.025
#: Bars a position must be held before it can be increased.
DEFAULT_MIN_HOLD_BARS = 4
#: Bars between two considered target sets.
DEFAULT_REBALANCE_BARS = 4
#: Session notional budget as a multiple of the session's starting NAV.
DEFAULT_TURNOVER_CAP = 1.0


@dataclass(frozen=True, slots=True)
class TradingRules:
    """Frequency, holding-period and turnover limits of one trading mode."""

    min_hold_bars: int = DEFAULT_MIN_HOLD_BARS
    rebalance_bars: int = DEFAULT_REBALANCE_BARS
    min_weight_band: float = DEFAULT_BAND
    turnover_daily_cap: float = DEFAULT_TURNOVER_CAP

    def to_dict(self) -> dict[str, Any]:
        return {
            "impl_version": TRADING_RULES_VERSION,
            "min_hold_bars": int(self.min_hold_bars),
            "rebalance_bars": int(self.rebalance_bars),
            "min_weight_band": round(float(self.min_weight_band), 6),
            "turnover_daily_cap": round(float(self.turnover_daily_cap), 6),
            "protective_actions_bypass": True,
        }


@dataclass(slots=True)
class TradingGate:
    """Stateful gate: remembers the last decision and the session budget.

    One instance belongs to one simulation. It is intentionally small so it can
    be embedded in a Gymnasium environment, a backtest loop or the paper worker
    without pulling in numpy-heavy dependencies.
    """

    rules: TradingRules = field(default_factory=TradingRules)
    last_decision_step: int = -(10**9)
    session_id: int = -1
    session_turnover: float = 0.0
    _entry_step: dict[str, int] = field(default_factory=dict)
    decisions_made: int = 0
    decisions_skipped_rebalance: int = 0
    increases_blocked_hold: int = 0
    changes_skipped_band: int = 0
    increases_blocked_turnover: int = 0

    # -- schedule ----------------------------------------------------------
    def reset(self) -> None:
        self.last_decision_step = -(10**9)
        self.session_id = -1
        self.session_turnover = 0.0
        self._entry_step.clear()
        self.decisions_made = 0
        self.decisions_skipped_rebalance = 0
        self.increases_blocked_hold = 0
        self.changes_skipped_band = 0
        self.increases_blocked_turnover = 0

    def due(self, step: int, session: int) -> bool:
        """Whether a target set may be produced at ``step``.

        A new **session** always allows a decision: refusing to act on the first
        bar of the day would leave overnight state unmanaged. When the answer is
        "yes" the step is recorded, so the next call measures distance from it
        rather than from an unrelated earlier bar.
        """
        if session != self.session_id:
            self.session_id = int(session)
            self.session_turnover = 0.0
            self.last_decision_step = int(step)
            return True
        if int(step) - int(self.last_decision_step) >= max(1, int(self.rules.rebalance_bars)):
            self.last_decision_step = int(step)
            return True
        return False

    @property
    def turnover_left(self) -> float:
        cap = float(self.rules.turnover_daily_cap)
        if cap <= 0:
            return float("inf")
        return max(0.0, cap - self.session_turnover)

    # -- filtering ---------------------------------------------------------
    def filter(
        self,
        *,
        step: int,
        targets: Mapping[str, float],
        held: Mapping[str, float],
        instrument_order: Sequence[str],
        increment_scale: float = 1.0,
    ) -> dict[str, float]:
        """Restrict ``targets`` so every remaining change is permitted.

        ``increment_scale`` converts a weight change into notional as a fraction
        of NAV; it is 1.0 for a portfolio quoted in NAV fractions and exists so a
        caller measuring in other units can stay exact.

        Returns the admitted target map, already clipped by the session turnover
        budget. Positions which must be **reduced** are never scaled down: the
        budget only limits increases, otherwise a stop-out could be prevented by
        an unrelated earlier purchase.
        """
        self.decisions_made += 1
        self.last_decision_step = int(step)
        band = float(self.rules.min_weight_band)
        hold = max(0, int(self.rules.min_hold_bars))

        increases: list[tuple[str, float]] = []
        admitted: dict[str, float] = {}
        for instrument in instrument_order:
            name = str(instrument)
            before = float(held.get(name, 0.0) or 0.0)
            after = float(targets.get(name, 0.0) or 0.0)
            delta = after - before
            if after <= 0.0 and before > 0.0:
                # A full exit is mandatory: a band must never turn a risk
                # reduction into an unchanged position.
                admitted[name] = 0.0
                self._entry_step.pop(name, None)
                continue
            if abs(delta) < band:
                if abs(delta) > 0.0:
                    self.changes_skipped_band += 1
                admitted[name] = before
                continue
            if delta > 0.0:
                entered = self._entry_step.get(name)
                if entered is not None and hold and int(step) - int(entered) < hold:
                    # Held too briefly to add: keep what we have, do not top up.
                    self.increases_blocked_hold += 1
                    admitted[name] = before
                    continue
                increases.append((name, delta))
                admitted[name] = before
                continue
            # A reduction or an exit is always admitted in full.
            admitted[name] = after
            if after <= 0.0:
                self._entry_step.pop(name, None)

        budget = self.turnover_left
        permitted = 0.0
        for _name, delta in increases:
            permitted += abs(delta * increment_scale) if increment_scale != 1.0 else abs(delta)
        if increases:
            if permitted <= budget or budget == float("inf"):
                for name, delta in increases:
                    admitted[name] = float(held.get(name, 0.0) or 0.0) + delta
                self.session_turnover += permitted
            else:
                # Pro-rata within the remaining budget keeps the outcome
                # independent of the order the instruments are listed in. The
                # band is *not* re-applied here: the budget already scaled every
                # increment down, and re-checking "is this change big enough"
                # against an already-reduced number dropped the whole purchase
                # (a 20-name equal-weight basket under a 0.25 budget bought
                # nothing at all, because each share fell below the band).
                scale = 0.0 if permitted <= 0 else max(0.0, budget / permitted)
                for name, delta in increases:
                    before = float(held.get(name, 0.0) or 0.0)
                    admitted[name] = before + delta * scale
                self.session_turnover += permitted * scale

        for instrument in instrument_order:
            name = str(instrument)
            if float(admitted.get(name, 0.0) or 0.0) > 0.0 and name not in self._entry_step:
                self._entry_step[name] = int(step)
        return admitted

    def note_turnover(self, notional_fraction: float) -> None:
        """Record turnover the caller executed outside :meth:`filter`."""
        if notional_fraction > 0:
            self.session_turnover += float(notional_fraction)

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.rules.to_dict(),
            "decisions_made": int(self.decisions_made),
            "decisions_skipped_rebalance": int(self.decisions_skipped_rebalance),
            "increases_blocked_hold": int(self.increases_blocked_hold),
            "changes_skipped_band": int(self.changes_skipped_band),
            "increases_blocked_turnover": int(self.increases_blocked_turnover),
            "session_turnover": round(float(self.session_turnover), 6),
        }


def session_of(steps: Sequence[Any]) -> np.ndarray:
    """Map bar timestamps to dense session ids, one id per calendar day.

    A bar's session is its Moscow trading date, not its UTC date: a 00:30 UTC bar
    belongs to the previous Moscow evening on some clocks, and grouping by UTC
    would merge two sessions. ``steps`` may hold ISO strings or datetimes.
    """
    from datetime import date, datetime

    keys: list[str] = []
    for value in steps:
        if isinstance(value, datetime):
            keys.append(value.date().isoformat())
        elif isinstance(value, date):
            keys.append(value.isoformat())
        else:
            text = str(value)
            keys.append(text[:10])
    order: dict[str, int] = {}
    result = np.zeros(len(keys), dtype=np.int64)
    for index, key in enumerate(keys):
        result[index] = order.setdefault(key, len(order))
    return result


__all__ = [
    "DEFAULT_BAND",
    "DEFAULT_MIN_HOLD_BARS",
    "DEFAULT_REBALANCE_BARS",
    "DEFAULT_TURNOVER_CAP",
    "TRADING_RULES_VERSION",
    "TradingGate",
    "TradingRules",
    "session_of",
]
