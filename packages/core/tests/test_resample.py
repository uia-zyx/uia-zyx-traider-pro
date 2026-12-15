"""Resampling tests: session-aware aggregation and causality of ``available_at``.

These encode the two invariants that a silent bug would destroy:

* a bucket NEVER spans two sessions (the night gap or the lunch break), because
  the screener and trainer would otherwise see a synthetic overnight return;
* ``available_at`` is never earlier than the bucket's true close, so a cut-off
  taken at bar close cannot see the bar it is deciding on.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import polars as pl
import pytest

from traider.market.resample import (
    DEFAULT_SOURCE_DELAY,
    resample,
    session_of,
    validate_interval,
)

pytestmark = pytest.mark.timeout(60)


def _frame(start: datetime, count: int, *, minute: int = 1) -> pl.DataFrame:
    rows = []
    for index in range(count):
        moment = start + timedelta(minutes=index * minute)
        rows.append(
            {
                "ts": moment,
                "available_at": moment + timedelta(minutes=minute),
                "open": 100.0 + index,
                "high": 200.0 + index,
                "low": 50.0 + index,
                "close": 100.5 + index,
                "volume": 10.0,
                "value": 1000.0,
                "interval_min": minute,
            }
        )
    frame = pl.DataFrame(rows)
    return frame.with_columns(
        pl.col("ts").cast(pl.Datetime("ms", "UTC")),
        pl.col("available_at").cast(pl.Datetime("ms", "UTC")),
    )


def test_resample_aggregates_ohlcv_correctly() -> None:
    start = datetime(2024, 5, 6, 7, 0, tzinfo=UTC)  # 10:00 MSK, main session
    out = resample(_frame(start, 60), 5, source_interval=1)

    assert out.height == 12
    first = out.row(0, named=True)
    assert first["open"] == 100.0
    assert first["close"] == 104.5  # close of the 5th bar
    assert first["high"] == 204.0
    assert first["low"] == 50.0
    assert first["volume"] == pytest.approx(50.0)
    assert first["partial"] is False


def test_resample_never_mixes_sessions() -> None:
    """Bars from 09:48 (morning) and 10:00 (main) must not share a bucket."""
    # 09:48 MSK == 06:48 UTC; morning session ends 09:49 MSK.
    morning_tail = datetime(2024, 5, 6, 6, 48, tzinfo=UTC)
    frame = _frame(morning_tail, 2)  # 09:48, 09:49 (morning)
    main_head = _frame(datetime(2024, 5, 6, 7, 0, tzinfo=UTC), 5)  # 10:00..10:04 (main)
    combined = pl.concat([frame, main_head], how="vertical_relaxed").sort("ts")

    out = resample(combined, 5, source_interval=1)
    # Sessions are separated, so no bucket may contain bars from both sides.
    for row in out.iter_rows(named=True):
        bucket_start = row["ts"]
        after = combined.filter(
            (pl.col("ts") >= bucket_start)
            & (pl.col("ts") < bucket_start + timedelta(minutes=5))
        )
        sessions = {session_of(moment) for moment in after.get_column("ts").to_list()}
        assert len(sessions) == 1, f"bucket at {bucket_start} mixes sessions {sessions}"


def test_resample_available_at_is_after_bucket_close() -> None:
    start = datetime(2024, 5, 6, 7, 0, tzinfo=UTC)
    out = resample(_frame(start, 120), 15, source_interval=1)
    assert out.height > 0
    for row in out.iter_rows(named=True):
        close_at = row["ts"] + timedelta(minutes=15)
        assert row["available_at"] >= close_at, "available_at precedes the bucket close"
        assert row["available_at"] >= close_at + DEFAULT_SOURCE_DELAY - timedelta(seconds=1)


def test_resample_excludes_partial_buckets_by_default() -> None:
    start = datetime(2024, 5, 6, 7, 0, tzinfo=UTC)
    # 7 bars into a 5-minute grid leaves a 2-bar tail.
    out_full = resample(_frame(start, 7), 5, source_interval=1)
    assert out_full.height == 1
    assert out_full["partial"].to_list() == [False]

    out_partial = resample(_frame(start, 7), 5, source_interval=1, include_partial=True)
    assert out_partial.height == 2
    assert out_partial["partial"].to_list() == [False, True]


def test_resample_identity_for_same_interval() -> None:
    start = datetime(2024, 5, 6, 7, 0, tzinfo=UTC)
    frame = _frame(start, 10)
    out = resample(frame, 1, source_interval=1)
    assert out.height == frame.height
    assert out.get_column("ts").is_sorted()


def test_resample_rejects_target_below_source() -> None:
    start = datetime(2024, 5, 6, 7, 0, tzinfo=UTC)
    with pytest.raises(ValueError):
        resample(_frame(start, 10), 1, source_interval=5)


@pytest.mark.parametrize("interval", [1, 5, 10, 15, 30, 60, 120, 180, 360])
def test_validate_interval_accepts_product_grid(interval: int) -> None:
    assert validate_interval(interval) == interval


@pytest.mark.parametrize("interval", [0, 2, 7, 45, 240, 1440])
def test_validate_interval_rejects_other_values(interval: int) -> None:
    from traider.errors import ValidationError

    with pytest.raises(ValidationError):
        validate_interval(interval)


def test_session_classification() -> None:
    from traider.timeutil import session_date_to_utc

    day = datetime(2024, 5, 6).date()
    assert session_of(session_date_to_utc(day, hour=7, minute=0)) == "morning"
    assert session_of(session_date_to_utc(day, hour=12, minute=0)) == "main"
    assert session_of(session_date_to_utc(day, hour=20, minute=0)) == "evening"
    assert session_of(session_date_to_utc(day, hour=2, minute=0)) == "off-session"
