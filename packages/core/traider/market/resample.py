"""Bar resampling — session-aware, never glues sessions together.

Facts verified against the live ISS API (see ``tests/test_moex_live.py``):

* ISS serves candle intervals ``1, 10, 60, 24, 7, 31`` — **not** 5;
* therefore every product interval in 5..360 minutes is aggregated locally
  from 1-minute bars;
* ISS candle ``begin``/``end`` are Moscow wall-clock strings without an offset.

Aggregation rules:

* buckets are aligned inside a *session* (MOEX day sessions are separated by a
  break and a night gap), so a bucket never mixes two sessions;
* a partial tail bucket is emitted only when explicitly requested, and is then
  flagged ``partial=True`` so the caller can exclude it from training;
* ``available_at`` is the bar's close plus the configured source delay, never
  earlier — this is what the causality guard checks.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import polars as pl

from ..timeutil import MSK

#: MOEX main session (TQBR) wall clock, Europe/Moscow.
MAIN_SESSION_START = time(10, 0)
MAIN_SESSION_END = time(18, 39)
MORNING_SESSION_START = time(6, 50)
MORNING_SESSION_END = time(9, 49)
EVENING_SESSION_START = time(19, 0)
EVENING_SESSION_END = time(23, 49)

#: Conservative availability delay for research (spec: explicitly documented).
DEFAULT_SOURCE_DELAY = timedelta(seconds=60)

VALID_INTERVALS = (1, 5, 10, 15, 30, 60, 120, 180, 360)


@dataclass(frozen=True, slots=True)
class SessionWindow:
    start: time
    end: time
    name: str

    def contains(self, moment: datetime) -> bool:
        local = moment.astimezone(MSK).time()
        return self.start <= local <= self.end


SESSIONS: tuple[SessionWindow, ...] = (
    SessionWindow(MORNING_SESSION_START, MORNING_SESSION_END, "morning"),
    SessionWindow(MAIN_SESSION_START, MAIN_SESSION_END, "main"),
    SessionWindow(EVENING_SESSION_START, EVENING_SESSION_END, "evening"),
)


def session_of(moment: datetime) -> str:
    for window in SESSIONS:
        if window.contains(moment):
            return window.name
    return "off-session"


def parse_iss_timestamp(raw: str) -> datetime:
    """ISS candle timestamps are Moscow wall clock without an offset."""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            naive = datetime.strptime(raw.strip(), fmt)
        except ValueError:
            continue
        return naive.replace(tzinfo=MSK).astimezone(UTC)
    raise ValueError(f"unrecognised ISS timestamp: {raw!r}")


def resample(
    frame: pl.DataFrame,
    interval_min: int,
    *,
    source_interval: int = 1,
    include_partial: bool = False,
    source_delay: timedelta = DEFAULT_SOURCE_DELAY,
) -> pl.DataFrame:
    """Aggregate 1-minute bars into ``interval_min`` buckets per session."""
    if interval_min < source_interval:
        raise ValueError("target interval must be >= source interval")
    if interval_min == source_interval:
        return frame.sort("ts")

    df = frame.sort("ts").with_columns(
        # Convert to Moscow wall clock, then drop the zone: Polars evaluates
        # .dt.hour()/.dt.minute() in UTC for tz-aware columns, which would make
        # every bucket collapse into a single UTC hour. A naive local timestamp
        # keeps the arithmetic in exchange-local time, which is what session
        # alignment requires.
        pl.col("ts")
        .dt.convert_time_zone("Europe/Moscow")
        .dt.replace_time_zone(None)
        .alias("_local")
    )
    df = df.with_columns(
        _session_expr().alias("_session"),
        pl.col("_local").dt.date().alias("_date"),
    )

    # Bucket index restarts inside each (date, session) so buckets never span
    # the lunch break or the night gap.
    df = df.with_columns(
        (
            (
                (
                    pl.col("_local").dt.hour().cast(pl.Int32) * 60
                    + pl.col("_local").dt.minute().cast(pl.Int32)
                )
                - _session_start_minute_expr()
            )
            .clip(lower_bound=0)
            // interval_min
        ).cast(pl.Int32).alias("_bucket")
    )

    # ``instrument_id``/``revision`` are per-partition constants, so they must be
    # carried through the aggregation explicitly: they are not reducible, and a
    # later ``select`` of a column the agg dropped raises ColumnNotFoundError.
    passthrough = [column for column in ("instrument_id", "revision") if column in df.columns]
    # ``group_by`` does not guarantee input order inside a group, so the
    # open/close ends are taken via an explicit ``sort_by("ts")`` rather than
    # relying on ``first()``/``last()`` happening to see rows in time order.
    grouped = df.group_by(["_date", "_session", "_bucket"]).agg(
        pl.col("ts").min().alias("ts"),
        pl.col("open").sort_by("ts").first().alias("open"),
        pl.col("high").max().alias("high"),
        pl.col("low").min().alias("low"),
        pl.col("close").sort_by("ts").last().alias("close"),
        pl.col("volume").sum().alias("volume"),
        pl.col("value").sum().alias("value"),
        pl.len().alias("_bars"),
        pl.col("available_at").max().alias("_last_available"),
        *[pl.col(column).first().alias(column) for column in passthrough],
    )

    expected = max(1, interval_min // source_interval)
    full = grouped.filter(pl.col("_bars") >= expected)
    partial = grouped.filter(pl.col("_bars") < expected)

    # Recompute availability from the true bar close: bucket start + interval,
    # plus the documented source delay. Never use the last input bar's stamp
    # alone, because a halted instrument would look "available" too early.
    full = full.with_columns(
        pl.max_horizontal(
            pl.col("ts")
            + pl.duration(minutes=interval_min)
            + pl.duration(seconds=int(source_delay.total_seconds())),
            pl.col("_last_available"),
        ).alias("available_at")
    )
    full = full.with_columns(
        pl.lit(interval_min, dtype=pl.Int32).alias("interval_min"),
        pl.lit(False).alias("partial"),
    )

    if include_partial and partial.height:
        partial = partial.with_columns(
            (pl.col("ts") + pl.duration(minutes=interval_min)).alias("available_at"),
            pl.lit(interval_min, dtype=pl.Int32).alias("interval_min"),
            pl.lit(True).alias("partial"),
        )
        result = pl.concat([full, partial], how="vertical_relaxed")
    else:
        result = full.with_columns(pl.lit(False).alias("partial"))

    keep = [
        "ts",
        "available_at",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "value",
        "interval_min",
        "partial",
    ]
    keep.extend(passthrough)
    return result.select(keep).sort("ts")


def _minutes_of_day(column: str = "_local") -> pl.Expr:
    """Minutes since local midnight, as Int32 (never overflows the day)."""
    return (
        pl.col(column).dt.hour().cast(pl.Int32) * 60
        + pl.col(column).dt.minute().cast(pl.Int32)
    )


def _session_expr() -> pl.Expr:
    """Session label computed vectorised from the local wall clock."""
    minutes = _minutes_of_day()
    return (
        pl.when(
            (minutes >= MORNING_SESSION_START.hour * 60 + MORNING_SESSION_START.minute)
            & (minutes <= MORNING_SESSION_END.hour * 60 + MORNING_SESSION_END.minute)
        )
        .then(pl.lit("morning"))
        .when(
            (minutes >= MAIN_SESSION_START.hour * 60 + MAIN_SESSION_START.minute)
            & (minutes <= MAIN_SESSION_END.hour * 60 + MAIN_SESSION_END.minute)
        )
        .then(pl.lit("main"))
        .when(
            (minutes >= EVENING_SESSION_START.hour * 60 + EVENING_SESSION_START.minute)
            & (minutes <= EVENING_SESSION_END.hour * 60 + EVENING_SESSION_END.minute)
        )
        .then(pl.lit("evening"))
        .otherwise(pl.lit("off-session"))
    )


def _session_start_minute_expr() -> pl.Expr:
    """Time-of-day (in minutes) the row's session begins."""
    morning = MORNING_SESSION_START.hour * 60 + MORNING_SESSION_START.minute
    main = MAIN_SESSION_START.hour * 60 + MAIN_SESSION_START.minute
    evening = EVENING_SESSION_START.hour * 60 + EVENING_SESSION_START.minute
    return (
        pl.when(pl.col("_session") == "morning")
        .then(pl.lit(morning, dtype=pl.Int32))
        .when(pl.col("_session") == "main")
        .then(pl.lit(main, dtype=pl.Int32))
        .when(pl.col("_session") == "evening")
        .then(pl.lit(evening, dtype=pl.Int32))
        .otherwise(_minutes_of_day())
    )


def validate_interval(interval_min: int) -> int:
    from ..errors import ValidationError

    if interval_min not in VALID_INTERVALS:
        raise ValidationError(
            f"interval {interval_min} is not supported",
            code="unsupported_interval",
            field_errors=[
                {
                    "field": "interval_min",
                    "message": f"allowed: {list(VALID_INTERVALS)}",
                    "code": "unsupported",
                }
            ],
        )
    return interval_min


def session_bounds(day: datetime) -> tuple[datetime, datetime]:
    """UTC bounds of the full trading day (morning..evening) for a date."""
    local_day = day.astimezone(MSK).date()
    start = datetime.combine(local_day, MORNING_SESSION_START, tzinfo=MSK).astimezone(UTC)
    end = datetime.combine(local_day, EVENING_SESSION_END, tzinfo=MSK).astimezone(UTC)
    return start, end


def to_msk_naive(value: datetime) -> datetime:
    return value.astimezone(ZoneInfo("Europe/Moscow")).replace(tzinfo=None)
