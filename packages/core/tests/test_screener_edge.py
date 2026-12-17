"""Admission edge tests: a lower bound, not a point estimate.

The screener used to admit an instrument when its validation expectancy was
positive. With four strategies raced per instrument and a few dozen trades, a
positive point estimate is not evidence — the screener run of 17.12.2026 showed
19 instruments with positive validation and almost all of them negative on the
test tail. These tests fix the rule: session-blocked lower bound, a stated
minimum of independent blocks, and "Недостаточно данных" instead of a number.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from traider.screener.edge import MIN_BLOCKS, assess_edge, block_by_session

BASE = datetime(2026, 1, 5, 7, 0, tzinfo=timezone.utc)


def _trades(per_day: int, days: int, *, net: float, start: int = 0) -> list[SimpleNamespace]:
    out = []
    for day in range(days):
        for index in range(per_day):
            moment = BASE + timedelta(days=day, minutes=5 * index)
            out.append(SimpleNamespace(entry_ts=moment, net_return=net))
    return out


class TestBlocks:
    def test_trades_group_by_session(self) -> None:
        trades = _trades(per_day=3, days=4, net=0.001)
        blocks = block_by_session(trades)
        assert len(blocks) == 4
        assert all(len(values) == 3 for values in blocks.values())


class TestInsufficient:
    def test_few_blocks_is_insufficient_not_zero(self) -> None:
        report = assess_edge(
            _trades(per_day=5, days=MIN_BLOCKS - 1, net=0.01),
            cost_bps=14.0,
            buffer_bps=5.0,
        ).to_dict()
        assert report["status"] == "insufficient"
        assert report["lower_bound_bps"] is None
        assert "Недостаточно данных" in report["reason"]

    def test_no_trades_is_insufficient(self) -> None:
        report = assess_edge([], cost_bps=14.0, buffer_bps=5.0).to_dict()
        assert report["status"] == "insufficient"
        assert report["trades"] == 0


class TestLowerBound:
    def test_strong_edge_passes(self) -> None:
        # 60 bps net per trade across 40 sessions: far above a 19 bps hurdle.
        report = assess_edge(
            _trades(per_day=4, days=40, net=0.006),
            cost_bps=14.0,
            buffer_bps=5.0,
        ).to_dict()
        assert report["status"] == "sufficient"
        assert report["lower_bound_bps"] > report["required_bps"]
        assert report["blocks"] == 40

    def test_tiny_edge_fails_despite_positive_mean(self) -> None:
        # A positive mean that a 19 bps hurdle and sampling noise can explain.
        report = assess_edge(
            _trades(per_day=4, days=40, net=0.0001),
            cost_bps=14.0,
            buffer_bps=5.0,
        ).to_dict()
        assert report["mean_bps"] == pytest.approx(1.0, abs=0.01)
        assert report["status"] == "negative"

    def test_bound_is_below_the_mean(self) -> None:
        report = assess_edge(
            _trades(per_day=3, days=30, net=0.004),
            cost_bps=14.0,
            buffer_bps=5.0,
        ).to_dict()
        assert report["lower_bound_bps"] <= report["mean_bps"]

    def test_reproducible_for_the_same_seed(self) -> None:
        trades = _trades(per_day=3, days=30, net=0.003)
        first = assess_edge(trades, cost_bps=14.0, buffer_bps=5.0, seed=7).to_dict()
        second = assess_edge(trades, cost_bps=14.0, buffer_bps=5.0, seed=7).to_dict()
        assert first == second

    def test_mixed_returns_are_not_averaged_away(self) -> None:
        trades = []
        for day in range(30):
            net = 0.02 if day % 2 == 0 else -0.019
            trades.append(SimpleNamespace(entry_ts=BASE + timedelta(days=day), net_return=net))
        report = assess_edge(trades, cost_bps=14.0, buffer_bps=5.0).to_dict()
        # Mean is positive (~5 bps) but the bound reflects the huge dispersion.
        assert report["mean_bps"] > 0
        assert report["status"] == "negative"
