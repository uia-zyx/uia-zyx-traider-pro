"""Parquet bar storage and DuckDB coverage queries.

Layout (partitioned by instrument then session date so incremental sync only
rewrites the affected partitions)::

    <parquet_root>/bars/interval=<m>/instrument_id=<id>/date=<YYYY-MM-DD>/part.parquet

Each row carries both the bar's event time (``ts``) and the moment the bar
became usable (``available_at``). ``available_at`` is what causality checks and
the replay clock consult; ``ts`` is only the candle's open time.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import threading
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Iterable

import polars as pl

from .config import get_settings
from .timeutil import utc_now_iso

BAR_SCHEMA: dict[str, pl.DataType] = {
    "ts": pl.Datetime(time_unit="ms", time_zone="UTC"),
    "available_at": pl.Datetime(time_unit="ms", time_zone="UTC"),
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "value": pl.Float64,
    "interval_min": pl.Int32,
    "instrument_id": pl.Utf8,
    "revision": pl.Int32,
}

_COLUMNS = list(BAR_SCHEMA)


@dataclass(frozen=True, slots=True)
class BarWriteResult:
    instrument_id: str
    day: str
    rows: int
    path: str
    checksum: str
    revision: int
    first_ts: str | None
    last_ts: str | None


class BarStore:
    """Content-addressed Parquet store for OHLCV bars."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or get_settings().parquet_root
        (self.root / "bars").mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    # -- paths -------------------------------------------------------------
    def partition_dir(self, instrument_id: str, interval_min: int, day: date | str) -> Path:
        day_str = day.isoformat() if isinstance(day, date) else str(day)
        safe_id = instrument_id.replace("/", "_").replace("\\", "_")
        return (
            self.root
            / "bars"
            / f"interval={int(interval_min)}"
            / f"instrument_id={safe_id}"
            / f"date={day_str}"
        )

    def partition_path(self, instrument_id: str, interval_min: int, day: date | str) -> Path:
        return self.partition_dir(instrument_id, interval_min, day) / "part.parquet"

    # -- write -------------------------------------------------------------
    def write_bars(
        self,
        instrument_id: str,
        interval_min: int,
        rows: Iterable[dict[str, Any]],
        *,
        revision: int = 1,
    ) -> BarWriteResult:
        materialized = [dict(row) for row in rows]
        if not materialized:
            raise ValueError("no bars to write")

        frame = pl.DataFrame(materialized, infer_schema_length=None)
        frame = self._normalize(
            frame, instrument_id=instrument_id, interval_min=interval_min, revision=revision
        )
        days = (
            frame.select(pl.col("ts").dt.date().alias("d")).unique().to_series().to_list()
        )
        if len(days) != 1:
            raise ValueError("write_bars handles exactly one session date per call")
        day = days[0]
        target = self.partition_path(instrument_id, interval_min, day)
        target.parent.mkdir(parents=True, exist_ok=True)

        with self._lock:
            existing = self._read_existing(target)
            if existing is not None:
                frame = (
                    pl.concat([existing, frame], how="vertical_relaxed")
                    .unique(subset=["ts"], keep="last")
                    .sort("ts")
                )
            tmp = target.with_suffix(".parquet.tmp")
            frame.write_parquet(tmp, compression="zstd", statistics=True)
            os.replace(tmp, target)  # atomic publish

        checksum = file_checksum(target)
        ts_series = frame.get_column("ts")
        return BarWriteResult(
            instrument_id=instrument_id,
            day=day.isoformat() if hasattr(day, "isoformat") else str(day),
            rows=frame.height,
            path=str(target),
            checksum=checksum,
            revision=revision,
            first_ts=ts_series.min().isoformat() if frame.height else None,  # type: ignore[union-attr]
            last_ts=ts_series.max().isoformat() if frame.height else None,  # type: ignore[union-attr]
        )

    def _normalize(
        self, frame: pl.DataFrame, *, instrument_id: str, interval_min: int, revision: int
    ) -> pl.DataFrame:
        for column in _COLUMNS:
            if column not in frame.columns:
                if column == "available_at":
                    frame = frame.with_columns(pl.col("ts").alias("available_at"))
                elif column == "revision":
                    frame = frame.with_columns(pl.lit(revision).cast(pl.Int32).alias("revision"))
                elif column == "interval_min":
                    frame = frame.with_columns(pl.lit(interval_min).cast(pl.Int32).alias("interval_min"))
                elif column == "instrument_id":
                    frame = frame.with_columns(pl.lit(instrument_id).alias("instrument_id"))
                elif column in {"value", "volume"}:
                    frame = frame.with_columns(pl.lit(0.0).alias(column))
                else:
                    raise ValueError(f"missing required bar column {column!r}")

        for column in ("ts", "available_at"):
            dtype = frame.schema[column]
            if dtype == pl.Utf8:
                frame = frame.with_columns(
                    pl.col(column).str.to_datetime(time_unit="ms", time_zone="UTC", strict=False)
                )
            elif isinstance(dtype, pl.Datetime) and dtype.time_zone is None:
                frame = frame.with_columns(pl.col(column).dt.replace_time_zone("UTC"))
        frame = frame.with_columns(
            pl.col("instrument_id").cast(pl.Utf8),
            pl.col("interval_min").cast(pl.Int32),
            pl.col("revision").cast(pl.Int32),
            *[
                pl.col(name).cast(pl.Float64)
                for name in ("open", "high", "low", "close", "volume", "value")
            ],
        )
        return frame.select([pl.col(name) for name in _COLUMNS]).sort("ts")

    def _read_existing(self, path: Path) -> pl.DataFrame | None:
        if not path.exists():
            return None
        with contextlib.suppress(Exception):
            return pl.read_parquet(path)
        return None

    # -- read --------------------------------------------------------------
    def read_recent(self, instrument_id: str, interval_min: int, limit: int) -> pl.DataFrame:
        """Latest bars only. Partitions are disjoint Moscow session dates."""
        if limit < 1:
            raise ValueError("positive bar limit required")
        root = self.root / "bars" / f"interval={int(interval_min)}" / f"instrument_id={instrument_id}"
        paths = sorted(root.glob("date=*/part.parquet"), reverse=True)
        chunks = []
        remaining = limit
        batch = min(64, max(1, limit * interval_min // 480))
        for i in range(0, len(paths), batch):
            group = paths[i:i + batch]
            try:
                frames = [pl.read_parquet(group)]
            except Exception:
                frames = []
                for path in group:
                    with contextlib.suppress(Exception):
                        frames.append(pl.read_parquet(path))
            chunks.extend(frames)
            remaining -= sum(frame.height for frame in frames)
            if remaining <= 0:
                break
        if not chunks:
            return empty_bars()
        return pl.concat(chunks, how="vertical_relaxed").sort("ts").tail(limit)

    def read_bars(
        self,
        instrument_id: str,
        interval_min: int,
        *,
        start_day: date | None = None,
        end_day: date | None = None,
        cutoff: str | None = None,
    ) -> pl.DataFrame:
        base = self.root / "bars" / f"interval={int(interval_min)}" / f"instrument_id={instrument_id}"
        if not base.exists():
            return empty_bars()
        paths: list[Path] = []
        for partition in sorted(base.glob("date=*")):
            day_str = partition.name.split("=", 1)[1]
            try:
                day_value = date.fromisoformat(day_str)
            except ValueError:
                continue
            if start_day and day_value < start_day:
                continue
            if end_day and day_value > end_day:
                continue
            part = partition / "part.parquet"
            if part.exists():
                paths.append(part)
        if not paths:
            return empty_bars()
        frame: pl.DataFrame | None = None
        if len(paths) > 1:
            # One native multi-file read instead of N Python-level reads; falls
            # back to the per-file loop if the files have mismatched schemas.
            with contextlib.suppress(Exception):
                frame = pl.read_parquet(paths)
        if frame is None:
            frames: list[pl.DataFrame] = []
            for part in paths:
                with contextlib.suppress(Exception):
                    frames.append(pl.read_parquet(part))
            if not frames:
                return empty_bars()
            frame = pl.concat(frames, how="vertical_relaxed")
        frame = frame.sort("ts")
        if cutoff:
            moment = pl.Series([cutoff]).str.to_datetime(time_unit="ms", time_zone="UTC")[0]
            frame = frame.filter(pl.col("available_at") <= moment)
        return frame

    def list_partitions(self, interval_min: int | None = None) -> list[Path]:
        base = self.root / "bars"
        if interval_min is not None:
            base = base / f"interval={int(interval_min)}"
        if not base.exists():
            return []
        if interval_min is None:
            return sorted(base.glob("interval=*/instrument_id=*/date=*/part.parquet"))
        return sorted(base.glob("instrument_id=*/date=*/part.parquet"))

    # -- coverage ----------------------------------------------------------
    def coverage_sql(self) -> str:
        """DuckDB view over every partition, for gap analysis."""
        glob = (self.root / "bars" / "interval=*" / "instrument_id=*" / "date=*" / "part.parquet").as_posix()
        return f"read_parquet('{glob}', hive_partitioning=true, union_by_name=true)"


class CoverageAnalyzer:
    """DuckDB-backed coverage/gap analysis (no Redis, no extra service)."""

    def __init__(self, store: BarStore | None = None) -> None:
        self.store = store or BarStore()

    def _connect(self):  # -> duckdb.DuckDBPyConnection
        import duckdb

        return duckdb.connect(database=":memory:")

    def has_data(self) -> bool:
        return bool(self.store.list_partitions())

    def summary(self, *, interval_min: int | None = None) -> dict[str, Any]:
        partitions = self.store.list_partitions(interval_min)
        if not partitions:
            return {
                "instruments": 0,
                "partitions": 0,
                "bars": 0,
                "first_ts": None,
                "last_ts": None,
                "intervals": [],
                "bytes": 0,
            }
        total_bytes = sum(path.stat().st_size for path in partitions)
        con = self._connect()
        try:
            glob = _glob_for(self.store.root, interval_min)
            row = con.execute(
                f"""
                SELECT COUNT(*) AS bars,
                       COUNT(DISTINCT instrument_id) AS instruments,
                       MIN(ts) AS first_ts,
                       MAX(ts) AS last_ts,
                       COUNT(DISTINCT interval_min) AS intervals
                FROM read_parquet(?, hive_partitioning=true, union_by_name=true)
                """,
                [glob],
            ).fetchone()
        finally:
            con.close()
        return {
            "instruments": int(row[1] or 0),
            "partitions": len(partitions),
            "bars": int(row[0] or 0),
            "first_ts": row[2].isoformat() if row[2] else None,
            "last_ts": row[3].isoformat() if row[3] else None,
            "intervals": (
                [int(interval_min)]
                if interval_min
                else sorted({_interval_of(p) for p in partitions})
            ),
            "bytes": total_bytes,
        }

    def gaps(
        self,
        instrument_id: str,
        interval_min: int,
        *,
        expected_per_session: int | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Session-date gaps and per-session shortfalls."""
        partitions = sorted(
            _dates_of(self.store.partition_dir(instrument_id, interval_min, date(1970, 1, 1)).parent)
        )
        if not partitions:
            return []
        con = self._connect()
        try:
            rows = con.execute(
                """
                SELECT date, COUNT(*) AS bars, MIN(ts) AS first_ts, MAX(ts) AS last_ts
                FROM read_parquet(?, hive_partitioning=true, union_by_name=true)
                GROUP BY date ORDER BY date
                """,
                [_glob_for(self.store.root, interval_min, instrument_id=instrument_id)],
            ).fetchall()
        finally:
            con.close()

        result: list[dict[str, Any]] = []
        previous: date | None = None
        for day_str, bars, first_ts, last_ts in rows:
            day_value = date.fromisoformat(str(day_str))
            shortfall = (
                max(0, int(expected_per_session) - int(bars)) if expected_per_session else 0
            )
            result.append(
                {
                    "date": day_value.isoformat(),
                    "bars": int(bars),
                    "expected": expected_per_session,
                    "shortfall": shortfall,
                    "first_ts": first_ts.isoformat() if first_ts else None,
                    "last_ts": last_ts.isoformat() if last_ts else None,
                    "calendar_gap_days": (day_value - previous).days if previous else None,
                }
            )
            previous = day_value
            if len(result) >= limit:
                break
        return result

    def dupe_check(self, *, interval_min: int | None = None) -> dict[str, Any]:
        con = self._connect()
        try:
            glob = _glob_for(self.store.root, interval_min)
            row = con.execute(
                """
                SELECT COUNT(*) FROM (
                    SELECT instrument_id, interval_min, ts, COUNT(*) AS n
                    FROM read_parquet(?, hive_partitioning=true, union_by_name=true)
                    GROUP BY 1,2,3 HAVING COUNT(*) > 1
                )
                """,
                [glob],
            ).fetchone()
        finally:
            con.close()
        return {"duplicate_keys": int(row[0] or 0), "ok": int(row[0] or 0) == 0}


def empty_bars() -> pl.DataFrame:
    return pl.DataFrame(schema=BAR_SCHEMA)


def file_checksum(path: Path, *, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _glob_for(root: Path, interval_min: int | None, *, instrument_id: str | None = None) -> str:
    base = root / "bars"
    if interval_min is not None:
        base = base / f"interval={int(interval_min)}"
    else:
        base = base / "interval=*"
    if instrument_id:
        base = base / f"instrument_id={instrument_id}"
    else:
        base = base / "instrument_id=*"
    return (base / "date=*" / "part.parquet").as_posix()


def _interval_of(path: Path) -> int:
    for part in path.parts:
        if part.startswith("interval="):
            with contextlib.suppress(ValueError):
                return int(part.split("=", 1)[1])
    return 0


def _dates_of(base: Path) -> list[date]:
    values: list[date] = []
    if not base.exists():
        return values
    for child in base.glob("date=*"):
        with contextlib.suppress(ValueError):
            values.append(date.fromisoformat(child.name.split("=", 1)[1]))
    return values


def parquet_stats(root: Path | None = None) -> dict[str, Any]:
    store = BarStore(root)
    partitions = store.list_partitions()
    return {
        "partitions": len(partitions),
        "bytes": sum(path.stat().st_size for path in partitions),
        "updated_at": utc_now_iso(),
    }
