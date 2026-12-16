"""Building a universe: only genuinely admissible rows, ranked deterministically.

The audit (§5 «Передача в лабораторию») found two problems in
``POST /api/v1/universes/build``:

* after a manual exclusion the endpoint took the next N rows of the stored order,
  so an instrument the screener had *rejected* (no score, zero trades, costs not
  covered) was promoted into the research universe;
* with equal scores the stored order fell back to instrument id, letting an
  alphabetically early ticker decide membership.

These tests pin the selection rule directly, so the economic meaning of the
universe does not depend on the order a list happened to arrive in.
"""

from __future__ import annotations

from typing import Any

from traider.routers.universes import _admissible


def _row(
    instrument_id: str,
    *,
    score: float | None,
    trades: int = 7,
    expectancy: float = 0.002,
    reason: str = "Балл определяет относительное место",
) -> dict[str, Any]:
    return {
        "instrument_id": instrument_id,
        "score": score,
        "trade_count": trades,
        "net_expectancy": expectancy,
        "selection_reason": reason,
    }


def test_a_rejected_instrument_is_not_promoted_after_an_exclusion() -> None:
    rows = [
        _row("inst_a", score=0.8),
        _row("inst_b", score=0.6),
        # The rest were rejected by the screener itself.
        _row("inst_c", score=0.0, trades=0, reason="Недостаточно наблюдений"),
        _row("inst_d", score=None),
        _row("inst_e", score=0.0, reason="Издержки не покрыты"),
    ]
    chosen = _admissible(rows, positions=2, candidates=4)
    assert [item["instrument_id"] for item in chosen] == ["inst_a", "inst_b"]


def test_an_empty_admission_stays_empty_instead_of_filling_the_slots() -> None:
    """«Допущены к входу» may contain zero rows; the caller keeps money free."""
    rows = [
        _row("inst_a", score=0.0, trades=0, reason="Недостаточно наблюдений"),
        _row("inst_b", score=None),
    ]
    assert _admissible(rows, positions=5, candidates=10) == []


def test_equal_scores_are_broken_by_measured_expectancy_then_id() -> None:
    rows = [
        _row("inst_z", score=0.5, expectancy=0.001),
        _row("inst_a", score=0.5, expectancy=0.003),
        _row("inst_m", score=0.5, expectancy=0.001),
    ]
    chosen = _admissible(rows, positions=3, candidates=10)
    assert [item["instrument_id"] for item in chosen] == ["inst_a", "inst_m", "inst_z"]


def test_the_ranking_does_not_depend_on_the_stored_row_order() -> None:
    rows = [
        _row("inst_a", score=0.4, expectancy=0.001),
        _row("inst_b", score=0.9, expectancy=0.004),
        _row("inst_c", score=0.7, expectancy=0.002),
    ]
    forward = [item["instrument_id"] for item in _admissible(rows, positions=3, candidates=10)]
    backward = [
        item["instrument_id"] for item in _admissible(list(reversed(rows)), positions=3, candidates=10)
    ]
    assert forward == backward == ["inst_b", "inst_c", "inst_a"]
