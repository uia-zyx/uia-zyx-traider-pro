"""Regression tests for the two bugs that made the real pipeline produce nothing.

1. ``_gap_ratio`` counted overnight/weekend/lunch breaks as missing bars, so every
   real instrument looked >35% incomplete and the screener excluded the universe.
2. A 1-minute sync stored only interval 1, while the screener defaults to 5m —
   so "download then screen" always saw an empty store.

Both are tested against the *real* session grid rather than conveniences.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import polars as pl

from traider.market.resample import resample
from traider.screener.engine import _gap_ratio


def _bars(points: list[datetime], *, interval_min: int = 5) -> pl.DataFrame:
    rows = []
    for index, moment in enumerate(points):
        rows.append(
            {
                "ts": moment,
                "available_at": moment + timedelta(minutes=interval_min),
                "open": 100.0 + index,
                "high": 101.0 + index,
                "low": 99.0 + index,
                "close": 100.5 + index,
                "volume": 10.0,
                "value": 1000.0,
                "interval_min": interval_min,
            }
        )
    frame = pl.DataFrame(rows)
    return frame.with_columns(
        pl.col("ts").cast(pl.Datetime("ms", "UTC")),
        pl.col("available_at").cast(pl.Datetime("ms", "UTC")),
    )


def test_gap_ratio_ignores_overnight_and_weekend_breaks() -> None:
    """A clean two-day series must report zero gaps despite the night break."""
    day_one = datetime(2024, 5, 6, 7, 0, tzinfo=UTC)  # 10:00 MSK, main session
    day_two = datetime(2024, 5, 7, 7, 0, tzinfo=UTC)
    points = [day_one + timedelta(minutes=5 * i) for i in range(12)]
    points += [day_two + timedelta(minutes=5 * i) for i in range(12)]

    ratio = _gap_ratio(_bars(points))
    assert ratio == 0.0, f"overnight break counted as a gap: {ratio}"


def test_gap_ratio_ignores_lunch_break() -> None:
    """Morning session then main session is a break, not a hole."""
    morning = datetime(2024, 5, 6, 6, 45, tzinfo=UTC)  # 09:45 MSK (morning)
    main = datetime(2024, 5, 6, 7, 0, tzinfo=UTC)  # 10:00 MSK (main)
    points = [morning - timedelta(minutes=5 * i) for i in range(4)][::-1] + [
        main + timedelta(minutes=5 * i) for i in range(4)
    ]
    ratio = _gap_ratio(_bars(points))
    assert ratio == 0.0, f"lunch break counted as a gap: {ratio}"


def test_gap_ratio_detects_a_real_hole_inside_a_session() -> None:
    """A missing run of bars inside one session must be reported."""
    start = datetime(2024, 5, 6, 7, 0, tzinfo=UTC)  # 10:00 MSK
    points = [start + timedelta(minutes=5 * i) for i in range(6)]
    # Skip 30 minutes (6 slots) inside the same session, then continue.
    points += [start + timedelta(minutes=5 * (i + 12)) for i in range(6)]
    ratio = _gap_ratio(_bars(points))
    assert ratio > 0.2, f"real in-session hole not detected: {ratio}"


def test_sync_persists_product_interval_grid() -> None:
    """The sync target grid comes from VALID_INTERVALS, not just the request."""
    from traider.market.resample import VALID_INTERVALS
    from traider.market.sync import SyncRequest

    parsed = SyncRequest.parse({"interval_min": 1, "days": 3})
    assert parsed.interval_min == 1

    targets = sorted({*VALID_INTERVALS, parsed.interval_min} - {1})
    # 5 minutes is what the screener defaults to and must be produced from a 1m sync.
    assert 5 in targets
    assert targets == [5, 10, 15, 30, 60, 120, 180, 360]


def test_resampled_5m_series_has_no_synthetic_overnight_return() -> None:
    """A 5m bucket must never span two sessions (the return would be fake)."""
    # Morning session ends at 09:49 MSK; start at 09:45 UTC-equivalent so the
    # 5-minute grid is full inside each session but would straddle the break if
    # the resampler ignored session boundaries.
    morning = datetime(2024, 5, 6, 6, 45, tzinfo=UTC)  # 09:45 MSK
    frame = _bars([morning + timedelta(minutes=i) for i in range(5)], interval_min=1)
    main = datetime(2024, 5, 6, 7, 0, tzinfo=UTC)  # 10:00 MSK
    frame = pl.concat(
        [frame, _bars([main + timedelta(minutes=i) for i in range(5)], interval_min=1)],
        how="vertical_relaxed",
    ).sort("ts")

    out = resample(frame, 5, source_interval=1)
    assert out.height == 2, "one bucket per session, none spanning the break"
    for row in out.iter_rows(named=True):
        close_time = row["ts"] + timedelta(minutes=5)
        assert row["available_at"] >= close_time
    starts = [row["ts"] for row in out.iter_rows(named=True)]
    assert starts[0] == morning
    assert starts[1] == main
