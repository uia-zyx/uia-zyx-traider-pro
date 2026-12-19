"""Incremental MOEX history loader.

``run_data_sync`` is the ``data_sync`` job handler and the only writer of bar
data into :class:`~traider.datastore.BarStore`. Storage contract enforced here:

* **the source series is always 1-minute ISS candles.** ISS serves only
  ``1, 10, 60, 24``, so every product interval in ``5..360`` is aggregated
  locally by :func:`traider.market.resample.resample` and never requested from
  the source;
* **one Parquet partition per (instrument, interval, session date).**
  ``BarStore.write_bars`` refuses frames spanning several dates, so rows are
  grouped by Moscow session date before writing;
* **causality.** ``available_at`` is the bar *close* plus the documented source
  delay (60 s); bars whose availability is still in the future are dropped
  instead of being written as if they were already known;
* **incremental.** ``(instrument, day)`` pairs recorded as ``complete`` (or as
  genuinely ``empty``) in ``bar_coverage`` are skipped unless ``force`` is set.
  A day that is still trading is stored as ``partial`` so a later sync refills
  it; a fetch *error* never writes coverage at all;
* **bounded concurrency and cancellation.** fetches run on a thread pool capped
  by ``settings.moex_max_concurrency`` and ``ctx.check_cancelled()`` is polled
  between units of work.

Every sync is summarised in one ``sync_runs`` row.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import polars as pl

from ..config import get_settings
from ..datastore import BAR_SCHEMA, BarStore
from ..db import Database, get_databases
from ..errors import FieldError, TraiderError, ValidationError
from ..ids import content_hash, new_id
from ..jobs import JobCancelled, JobContext
from ..timeutil import MSK, to_iso, utc_now, utc_to_session_date
from .iss import CANDLES_PAGE_SIZE, MoexClient
from .resample import (
    DEFAULT_SOURCE_DELAY,
    SESSIONS,
    VALID_INTERVALS,
    parse_iss_timestamp,
    resample,
    validate_interval,
)

#: Columns of a bar row as accepted by ``BarStore.write_bars``.
BAR_FIELDS: tuple[str, ...] = (
    "ts",
    "available_at",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "value",
)

#: ISS returns 500 candles per page; this caps a runaway pagination loop.
DEFAULT_MAX_PAGES = 200

#: How many days back a default (unparameterised) sync looks.
DEFAULT_WINDOW_DAYS = 5

#: ``trading_status`` values considered tradable when no explicit list is given.
TRADABLE_STATUSES: tuple[str, ...] = ("T", "A", "ok", "trading")

#: Coverage states that make a ``(instrument, day)`` pair skippable.
#: ``complete`` = fully loaded, ``empty`` = the source returned no bars for the
#: window (weekend/holiday). Both are only re-read when ``force`` is set.
SKIPPABLE_COVERAGE: tuple[str, ...] = ("complete", "empty")


@dataclass(slots=True)
class SyncRequest:
    """Validated ``data_sync`` request."""

    interval_min: int
    start_day: date
    end_day: date
    instrument_ids: list[str] | None
    force: bool
    max_pages: int

    @classmethod
    def parse(cls, raw: dict[str, Any] | None) -> SyncRequest:
        request = dict(raw or {})
        interval_min = request.get("interval_min", 1)
        if isinstance(interval_min, bool) or not isinstance(interval_min, int):
            raise ValidationError(
                "interval_min must be an integer number of minutes",
                code="invalid_interval",
                field_errors=[_fe("interval_min", "ожидалось целое число минут")],
            )
        interval_min = validate_interval(interval_min)

        end_day = _parse_day(request.get("end_day"), field="end_day") or utc_to_session_date(utc_now())
        start_day = _parse_day(request.get("start_day"), field="start_day")
        if start_day is None:
            raw_days = request.get("days", DEFAULT_WINDOW_DAYS)
            try:
                span = int(raw_days)
            except (TypeError, ValueError):
                span = DEFAULT_WINDOW_DAYS
            start_day = end_day - timedelta(days=max(1, span) - 1)
        if start_day > end_day:
            raise ValidationError(
                "start_day must not be after end_day",
                code="invalid_window",
                field_errors=[_fe("start_day", "начало позже конца")],
            )
        if (end_day - start_day).days > 366:
            raise ValidationError(
                "window is too large for one sync job; split it into several jobs",
                code="window_too_large",
                field_errors=[_fe("start_day", "максимум 366 дней на задачу", "too_large")],
            )

        raw_ids = request.get("instrument_ids")
        instrument_ids: list[str] | None = None
        if raw_ids:
            if not isinstance(raw_ids, (list, tuple)) or not all(isinstance(item, str) for item in raw_ids):
                raise ValidationError(
                    "instrument_ids must be a list of ids",
                    code="invalid_instruments",
                    field_errors=[_fe("instrument_ids", "ожидался список идентификаторов")],
                )
            cleaned = [item.strip() for item in raw_ids if item.strip()]
            instrument_ids = cleaned or None

        raw_pages = request.get("max_pages", DEFAULT_MAX_PAGES)
        try:
            max_pages = int(raw_pages)
        except (TypeError, ValueError):
            max_pages = DEFAULT_MAX_PAGES
        if max_pages < 1:
            max_pages = DEFAULT_MAX_PAGES

        return cls(
            interval_min=interval_min,
            start_day=start_day,
            end_day=end_day,
            instrument_ids=instrument_ids,
            force=bool(request.get("force", False)),
            max_pages=max_pages,
        )


@dataclass(slots=True)
class InstrumentTarget:
    """One (security, board) pair to download."""

    instrument_id: str
    secid: str
    board: str


@dataclass(slots=True)
class FetchOutcome:
    """Result of one instrument's download.

    ``truncated`` is set when the page budget ran out before the requested
    window was read. The rows that did arrive are still written, but the days
    that were never fetched must **not** be marked «пустой день»: that would make
    them permanently skippable and leave a silent hole in the history.
    """

    target: InstrumentTarget
    rows: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    truncated: bool = False


def run_data_sync(ctx: JobContext) -> dict[str, Any]:
    """Download candles and persist the 1-minute and aggregated series."""
    return sync_history(ctx, SyncRequest.parse(ctx.request))


def sync_history(ctx: JobContext, parsed: SyncRequest, *, manifest_id: str | None = None) -> dict[str, Any]:
    """Run one history download for an already validated request.

    Public so the screener and the trainer can prepare missing history inside
    their own job instead of asking the user to visit the Data screen first.
    The 1-minute ISS series is always the source; every product interval is
    aggregated locally.
    """
    settings = get_settings()
    market_db = get_databases().market
    store = BarStore(settings.parquet_root)
    client = MoexClient()

    targets = _resolve_targets(market_db, parsed.instrument_ids)
    sync_id = new_id("sync")
    started = utc_now()
    market_db.execute(
        "INSERT INTO sync_runs(sync_id, job_id, status, interval_min, start_day, end_day,"
        " instrument_ids, started_at) VALUES(?,?,?,?,?,?,?,?)",
        (
            sync_id,
            ctx.job_id,
            "running",
            parsed.interval_min,
            parsed.start_day.isoformat(),
            parsed.end_day.isoformat(),
            json.dumps([target.instrument_id for target in targets]),
            to_iso(started),
        ),
    )

    if not targets:
        detail = {
            "sync_id": sync_id,
            "status": "empty",
            "interval_min": parsed.interval_min,
            "start_day": parsed.start_day.isoformat(),
            "end_day": parsed.end_day.isoformat(),
            "instruments": 0,
            "bars_written": 0,
            "message": "Нет инструментов для синхронизации: сначала обновите справочник рынка",
        }
        _finish_sync_run(
            market_db, sync_id=sync_id, status="empty", written=0, gaps=0, failures=[], detail=detail
        )
        ctx.log("синхронизация: нет инструментов в справочнике", level="warn")
        return detail

    days = _day_range(parsed.start_day, parsed.end_day)
    pending: list[InstrumentTarget] = []
    skipped_pairs = 0
    for target in targets:
        todo = [
            day
            for day in days
            if parsed.force
            or not _coverage_settled(market_db, target.instrument_id, parsed.interval_min, day)
        ]
        skipped_pairs += len(days) - len(todo)
        if todo:
            pending.append(target)

    if not pending:
        detail = {
            "sync_id": sync_id,
            "status": "up_to_date",
            "interval_min": parsed.interval_min,
            "start_day": parsed.start_day.isoformat(),
            "end_day": parsed.end_day.isoformat(),
            "instruments": len(targets),
            "skipped_pairs": skipped_pairs,
            "bars_written": 0,
            "message": "История уже загружена за выбранный период",
        }
        _finish_sync_run(
            market_db,
            sync_id=sync_id,
            status="up_to_date",
            written=0,
            gaps=0,
            failures=[],
            detail=detail,
        )
        # The manifest still has to learn the measured facts: a dataset created
        # for history that is already stored used to return here and stay at
        # bar_count=0 for ever, so the catalog showed an empty dataset over a
        # full local store.
        _refresh_manifest(manifest_id or ctx.request.get("manifest_id"), parsed=parsed, detail=detail)
        ctx.progress(1.0, stage="Готово", message="Данные уже актуальны")
        return detail

    ctx.progress(0.0, stage="Загрузка", message=f"Инструментов: {len(pending)}")
    now = utc_now()
    outcomes = _fetch_all(
        ctx,
        client=client,
        targets=pending,
        start_day=parsed.start_day,
        end_day=parsed.end_day,
        max_pages=parsed.max_pages,
        source_delay=DEFAULT_SOURCE_DELAY,
        now=now,
    )

    bars_written = 0
    gaps_found = 0
    failures: list[dict[str, Any]] = []
    per_instrument: list[dict[str, Any]] = []
    truncated_instruments = 0
    completed = 0
    total_units = max(1, len(outcomes))

    for outcome in outcomes:
        ctx.check_cancelled()
        completed += 1
        if outcome.error is not None:
            failures.append({"instrument_id": outcome.target.instrument_id, "error": outcome.error})
            per_instrument.append(
                {"instrument_id": outcome.target.instrument_id, "error": outcome.error, "bars": 0}
            )
            ctx.progress(completed / total_units, stage="Загрузка", message=f"{outcome.target.secid}: ошибка")
            continue

        if outcome.truncated:
            truncated_instruments += 1

        try:
            written, gaps = _persist_instrument(
                market_db,
                store=store,
                target=outcome.target,
                rows=outcome.rows,
                interval_min=parsed.interval_min,
                start_day=parsed.start_day,
                end_day=parsed.end_day,
                now=now,
                truncated=outcome.truncated,
            )
        except Exception as exc:  # noqa: BLE001 - one instrument must not abort the sync
            message = f"{type(exc).__name__}: {exc}"
            failures.append({"instrument_id": outcome.target.instrument_id, "error": message})
            per_instrument.append(
                {"instrument_id": outcome.target.instrument_id, "error": message, "bars": 0}
            )
            ctx.log(f"синхронизация {outcome.target.secid}: {message}", level="warn")
            ctx.progress(completed / total_units, stage="Загрузка", message=f"{outcome.target.secid}: ошибка")
            continue

        bars_written += written
        gaps_found += gaps
        per_instrument.append(
            {
                "instrument_id": outcome.target.instrument_id,
                "secid": outcome.target.secid,
                "bars": written,
                "gap_days": gaps,
            }
        )
        ctx.progress(
            completed / total_units, stage="Загрузка", message=f"{outcome.target.secid}: {written} баров"
        )

    status = "complete" if not failures else ("partial" if bars_written else "failed")
    detail = {
        "sync_id": sync_id,
        "status": status,
        "interval_min": parsed.interval_min,
        "start_day": parsed.start_day.isoformat(),
        "end_day": parsed.end_day.isoformat(),
        "instruments_requested": len(targets),
        "instruments_synced": len(pending),
        "skipped_pairs": skipped_pairs,
        "bars_written": bars_written,
        "gap_days": gaps_found,
        "truncated": truncated_instruments > 0,
        "truncated_instruments": truncated_instruments,
        "failures": failures,
        "per_instrument": per_instrument,
        "source_interval_min": 1,
        "source_delay_seconds": int(DEFAULT_SOURCE_DELAY.total_seconds()),
    }
    _finish_sync_run(
        market_db,
        sync_id=sync_id,
        status=status,
        written=bars_written,
        gaps=gaps_found,
        failures=failures,
        detail=detail,
    )
    if status == "failed":
        raise TraiderError(
            "Не удалось загрузить историю: источник недоступен",
            code="sync_failed",
            status_code=503,
            retryable=True,
            details={"sync_id": sync_id, "failures": failures[:5]},
        )
    _refresh_manifest(manifest_id or ctx.request.get("manifest_id"), parsed=parsed, detail=detail)
    return detail


def _refresh_manifest(
    manifest_id: str | None,
    *,
    parsed: SyncRequest,
    detail: dict[str, Any],
) -> None:
    """Fill in a dataset manifest once its download job has finished.

    The manifest is created as ``preparing`` by the provider endpoint so the
    catalog never advertises bars that do not exist. Here the measured bar count
    and time bounds are written from what actually landed in the store — never
    from the request.

    The measurement is scoped to **this manifest's instruments and window**.
    A store-wide summary was used before, so every monthly manifest inherited the
    global first/last timestamp and the total bar count of everything ever
    downloaded; training on such a manifest then read (and advertised) far more
    history than it had requested.
    """
    if not manifest_id:
        return
    market_db = get_databases().market
    models_db = get_databases().models
    existing = models_db.query_one(
        "SELECT * FROM dataset_manifests WHERE manifest_id=?", (manifest_id,)
    )
    if existing is None:
        return

    synced_ids = [
        str(item.get("instrument_id"))
        for item in detail.get("per_instrument", [])
        if item.get("instrument_id")
    ]
    if not synced_ids:
        payload = json.loads(existing.get("instruments") or "[]")
        synced_ids = [str(entry) for entry in payload if entry]

    bars, first_ts, last_ts = _measure_window(
        instruments=synced_ids,
        interval_min=parsed.interval_min,
        start_day=parsed.start_day,
        end_day=parsed.end_day,
    )
    if bars == 0:
        # Nothing landed: keep the requested bounds so the dataset stays
        # empty-but-honest instead of inheriting dates from other downloads.
        first_ts = f"{parsed.start_day.isoformat()}T00:00:00Z"
        last_ts = f"{parsed.end_day.isoformat()}T23:59:59Z"
    now = to_iso(utc_now())
    models_db.execute(
        """
        UPDATE dataset_manifests
           SET instruments=?, bar_count=?, start_at=?, end_at=?,
               quality=?, availability=?, updated_at=?
         WHERE manifest_id=?
        """,
        (
            json.dumps(synced_ids),
            int(bars),
            first_ts,
            last_ts,
            json.dumps(
                {
                    "status": detail.get("status"),
                    "sync_id": detail.get("sync_id"),
                    "bars_written": detail.get("bars_written", 0),
                    "gap_days": detail.get("gap_days", 0),
                    "truncated": bool(detail.get("truncated")),
                }
            ),
            "verified",
            now,
            manifest_id,
        ),
    )


def _measure_window(
    *,
    instruments: list[str],
    interval_min: int,
    start_day: date,
    end_day: date,
) -> tuple[int, str | None, str | None]:
    """Count bars actually stored for ``instruments`` inside the window."""
    from ..datastore import BarStore

    store = BarStore(get_settings().parquet_root)
    total = 0
    first: str | None = None
    last: str | None = None
    for instrument in instruments:
        frame = store.read_bars(
            instrument, interval_min, start_day=start_day, end_day=end_day
        )
        if frame.height == 0:
            continue
        total += frame.height
        candidate_first = frame["ts"].min()
        candidate_last = frame["ts"].max()
        if candidate_first is not None:
            stamp = _iso_from_summary(candidate_first)
            first = stamp if first is None or stamp < first else first
        if candidate_last is not None:
            stamp = _iso_from_summary(candidate_last)
            last = stamp if last is None or stamp > last else last
    return total, first, last


def _iso_from_summary(value: Any) -> str | None:
    """Normalise a measured partition timestamp to a UTC Z string."""
    if value is None:
        return None
    try:
        from ..timeutil import to_iso as _to
        from ..timeutil import from_iso as _from

        return _to(_from(str(value)))
    except (ValueError, TypeError):
        return str(value)


# ---------------------------------------------------------------------------
# Target resolution
# ---------------------------------------------------------------------------


def _resolve_targets(market_db: Database, instrument_ids: list[str] | None) -> list[InstrumentTarget]:
    if instrument_ids:
        placeholders = ",".join("?" for _ in instrument_ids)
        rows = market_db.query_all(
            "SELECT instrument_id, secid, board FROM instruments"
            f" WHERE instrument_id IN ({placeholders})"  # noqa: S608 - placeholders only
            " ORDER BY instrument_id",
            instrument_ids,
        )
    else:
        status_placeholders = ",".join("?" for _ in TRADABLE_STATUSES)
        rows = market_db.query_all(
            "SELECT instrument_id, secid, board FROM instruments"
            f" WHERE trading_status IN ({status_placeholders})"  # noqa: S608 - placeholders only
            " ORDER BY instrument_id",
            TRADABLE_STATUSES,
        )
        if not rows:
            # Never silently sync "everything" when the catalog carries no status
            # yet: bound the default so a cold start cannot hammer the source.
            rows = market_db.query_all(
                "SELECT instrument_id, secid, board FROM instruments ORDER BY instrument_id LIMIT 100"
            )
    return [
        InstrumentTarget(
            instrument_id=str(row["instrument_id"]),
            secid=str(row["secid"]),
            board=str(row["board"]),
        )
        for row in rows
    ]


def _day_range(start_day: date, end_day: date) -> list[date]:
    return [start_day + timedelta(days=offset) for offset in range((end_day - start_day).days + 1)]


def _coverage_settled(market_db: Database, instrument_id: str, interval_min: int, day: date) -> bool:
    row = market_db.query_one(
        "SELECT status FROM bar_coverage WHERE instrument_id=? AND interval_min=? AND day=?",
        (instrument_id, interval_min, day.isoformat()),
    )
    return row is not None and str(row["status"]) in SKIPPABLE_COVERAGE


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------


def _fetch_all(
    ctx: JobContext,
    *,
    client: MoexClient,
    targets: list[InstrumentTarget],
    start_day: date,
    end_day: date,
    max_pages: int,
    source_delay: timedelta,
    now: datetime,
) -> list[FetchOutcome]:
    """Fetch every target with bounded concurrency; preserves input order."""
    settings = get_settings()
    workers = max(1, min(settings.moex_max_concurrency, len(targets)))
    outcomes: dict[str, FetchOutcome] = {}

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="traider-sync") as pool:
        futures: dict[Future[FetchOutcome], InstrumentTarget] = {
            pool.submit(
                _fetch_instrument,
                client,
                target,
                start_day=start_day,
                end_day=end_day,
                max_pages=max_pages,
                source_delay=source_delay,
                now=now,
            ): target
            for target in targets
        }
        for future in as_completed(futures):
            if ctx.cancellation_requested():
                for pending_future in futures:
                    pending_future.cancel()
                raise JobCancelled()
            target = futures[future]
            try:
                outcomes[target.instrument_id] = future.result()
            except Exception as exc:  # noqa: BLE001 - reported per instrument
                outcomes[target.instrument_id] = FetchOutcome(
                    target=target, error=f"{type(exc).__name__}: {exc}"
                )
    return [outcomes[target.instrument_id] for target in targets if target.instrument_id in outcomes]


def _fetch_instrument(
    client: MoexClient,
    target: InstrumentTarget,
    *,
    start_day: date,
    end_day: date,
    max_pages: int,
    source_delay: timedelta,
    now: datetime,
) -> FetchOutcome:
    """Pull one instrument's 1-minute candles and normalise them to bar dicts.

    ISS paginates candles with a plain ``start`` offset and exposes **no** cursor
    block (verified live). ``start`` is a **row offset**, not a page number, so
    the loop advances it by ``CANDLES_PAGE_SIZE`` and stops at the first short or
    empty page. ``from``/``till`` are calendar dates in exchange time, so the
    request window carries a one-day margin on each side and rows are filtered by
    session date locally.

    The window is requested **month by month**. A year of 1-minute candles is
    ~120 000 rows (240 pages), which exceeded the page budget and used to cut the
    history off mid-window; one calendar month is ~16 000 rows (33 pages) and
    always fits, so the budget no longer decides how much history exists.
    """
    collected: list[dict[str, Any]] = []
    truncated = False
    for chunk_start, chunk_end in _month_chunks(start_day, end_day):
        chunk_rows, chunk_truncated = _fetch_range(
            client,
            target,
            start_day=chunk_start,
            end_day=chunk_end,
            max_pages=max_pages,
        )
        collected.extend(chunk_rows)
        truncated = truncated or chunk_truncated

    return FetchOutcome(
        target=target,
        rows=normalise_rows(
            collected,
            interval_min=1,
            source_delay=source_delay,
            now=now,
            start_day=start_day,
            end_day=end_day,
        ),
        truncated=truncated,
    )


def _month_chunks(start_day: date, end_day: date) -> list[tuple[date, date]]:
    """Split a window into calendar-month slices, inclusive on both ends."""
    chunks: list[tuple[date, date]] = []
    cursor = start_day
    while cursor <= end_day:
        if cursor.month == 12:
            next_month = date(cursor.year + 1, 1, 1)
        else:
            next_month = date(cursor.year, cursor.month + 1, 1)
        last = min(end_day, date.fromordinal(next_month.toordinal() - 1))
        chunks.append((cursor, last))
        cursor = date.fromordinal(last.toordinal() + 1)
    return chunks


def _fetch_range(
    client: MoexClient,
    target: InstrumentTarget,
    *,
    start_day: date,
    end_day: date,
    max_pages: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Read one date range page by page. Returns ``(rows, truncated)``."""
    start = datetime.combine(start_day - timedelta(days=1), time(12, 0), tzinfo=UTC)
    end = datetime.combine(end_day + timedelta(days=1), time(12, 0), tzinfo=UTC)

    collected: list[dict[str, Any]] = []
    page_index = 0
    offset = 0
    truncated = False
    while page_index < max_pages:
        page = client.fetch_candles_page(
            target.secid,
            board=target.board,
            interval=1,
            start=start,
            end=end,
            start_page=offset,
        )
        if not page.rows:
            break
        collected.extend(dict(row) for row in page.rows)
        if len(page.rows) < CANDLES_PAGE_SIZE:
            break
        page_index += 1
        offset += CANDLES_PAGE_SIZE
    else:
        # The loop ended on the page budget, not on a short page: the source had
        # more rows for this range than we were allowed to read.
        truncated = True
    return collected, truncated


def normalise_rows(
    rows: Iterable[dict[str, Any]],
    *,
    interval_min: int,
    source_delay: timedelta,
    now: datetime,
    start_day: date | None = None,
    end_day: date | None = None,
) -> list[dict[str, Any]]:
    """ISS candle rows -> bar dicts, dropping bars that are not knowable yet."""
    bars: list[dict[str, Any]] = []
    for row in rows:
        raw_ts = row.get("begin")
        if raw_ts is None:
            continue
        try:
            opened = parse_iss_timestamp(str(raw_ts))
        except ValueError:
            continue
        closed = opened + timedelta(minutes=interval_min)
        available = closed + source_delay
        if available > now:
            # The bar has not closed yet (or is still inside the source delay):
            # writing it would inject information nobody could have had.
            continue
        session_day = utc_to_session_date(opened)
        if start_day is not None and session_day < start_day:
            continue
        if end_day is not None and session_day > end_day:
            continue
        try:
            open_price = float(row.get("open"))
            close_price = float(row.get("close"))
            high_price = float(row.get("high"))
            low_price = float(row.get("low"))
        except (TypeError, ValueError):
            continue
        if not all(_finite(value) for value in (open_price, close_price, high_price, low_price)):
            continue
        bars.append(
            {
                "ts": opened,
                "available_at": available,
                "open": open_price,
                "high": high_price,
                "low": low_price,
                "close": close_price,
                "volume": _as_float(row.get("volume")),
                "value": _as_float(row.get("value")),
                "interval_min": interval_min,
            }
        )
    bars.sort(key=lambda item: item["ts"])
    return bars


# ---------------------------------------------------------------------------
# Persist
# ---------------------------------------------------------------------------


def _persist_instrument(
    market_db: Database,
    *,
    store: BarStore,
    target: InstrumentTarget,
    rows: list[dict[str, Any]],
    interval_min: int,
    start_day: date,
    end_day: date,
    now: datetime,
    truncated: bool = False,
) -> tuple[int, int]:
    """Write the 1-minute series (and its aggregation). Returns ``(bars, gaps)``.

    When the download was truncated by the page budget, days without rows are
    left *unrecorded* instead of being written as ``empty``. A recorded empty day
    is skipped by every later sync, so marking an unread day empty would hide the
    hole permanently; an unrecorded day simply gets fetched next time.
    A truncated response may also end inside a day. Since the caller only
    supplies a range-wide flag, conservatively keep observed days partial.
    """
    by_day = _group_by_session_day(rows)
    requested_days = _day_range(start_day, end_day)
    written = 0
    gaps = 0

    for day in requested_days:
        day_rows = by_day.get(day, [])
        if not day_rows:
            gaps += 1
            if truncated:
                # Never claim a day is empty when it was simply not read.
                continue
            for target_interval in {1, interval_min}:
                _record_coverage(
                    market_db,
                    instrument_id=target.instrument_id,
                    interval_min=target_interval,
                    day=day,
                    rows=0,
                    first_ts=None,
                    last_ts=None,
                    checksum=None,
                    available_at=None,
                    status="empty",
                )
            continue
        revision = _next_revision(market_db, target.instrument_id, 1, day)
        result = store.write_bars(target.instrument_id, 1, day_rows, revision=revision)
        written += result.rows
        _record_coverage(
            market_db,
            instrument_id=target.instrument_id,
            interval_min=1,
            day=day,
            rows=result.rows,
            first_ts=result.first_ts,
            last_ts=result.last_ts,
            checksum=result.checksum,
            available_at=_iso(max(row["available_at"] for row in day_rows)),
            revision=revision,
            status="partial" if truncated else _coverage_status(day, now=now),
        )

    # A 1-minute download is the single source of truth: aggregate **every**
    # product interval from it in one pass. Downloading 5-minute candles
    # separately would double the ISS load and still not produce 15/30/60/120/
    # 180/360, so the product grid is always derived locally, per session.
    #
    # The requested interval is included, as is 5 (the screener's default). This
    # is what makes "download once, then screen at 5m / backtest at 60m" work
    # without forcing the user to re-download the same history per timeframe.
    extra = sum(
        _aggregate_stored_intervals(
            market_db,
            store=store,
            instrument_id=target.instrument_id,
            start_day=start_day,
            end_day=end_day,
            intervals=sorted({*VALID_INTERVALS, interval_min} - {1}),
            now=now,
        )
    )
    return written + extra, gaps


def _aggregate_stored_intervals(
    market_db: Database,
    *,
    store: BarStore,
    instrument_id: str,
    start_day: date,
    end_day: date,
    intervals: Iterable[int],
    now: datetime,
) -> list[int]:
    """Aggregate already stored 1-minute bars into product intervals.

    Returns the bars written per interval. No network access: this is the
    cheap path used when 1-minute history exists but a requested timeframe
    does not (for example the hourly screener on an existing 5-minute dataset).
    """
    source_frame = store.read_bars(
        instrument_id, 1, start_day=start_day, end_day=end_day, cutoff=to_iso(now)
    )
    if source_frame.height == 0:
        return []
    written_per_interval: list[int] = []
    for target_interval in sorted(set(intervals)):
        if target_interval <= 1:
            continue
        aggregated = resample(
            source_frame, target_interval, source_interval=1, include_partial=False
        )
        if aggregated.height == 0:
            continue
        aggregated = aggregated.with_columns(
            pl.col("ts").dt.convert_time_zone("Europe/Moscow").dt.date().alias("_day")
        )
        total = 0
        for bucket in aggregated.partition_by("_day", maintain_order=True, as_dict=False):
            if bucket.height == 0:
                continue
            day_value = bucket.get_column("_day")[0]
            source_coverage = market_db.query_one(
                "SELECT status FROM bar_coverage WHERE instrument_id=? AND interval_min=1 AND day=?",
                (instrument_id, day_value.isoformat()),
            )
            source_partial = source_coverage is not None and source_coverage["status"] == "partial"
            day_rows = [
                {column: row[column] for column in BAR_FIELDS} for row in bucket.to_dicts()
            ]
            revision = _next_revision(market_db, instrument_id, target_interval, day_value)
            result = store.write_bars(
                instrument_id, target_interval, day_rows, revision=revision
            )
            total += result.rows
            _record_coverage(
                market_db,
                instrument_id=instrument_id,
                interval_min=target_interval,
                day=day_value,
                rows=result.rows,
                first_ts=result.first_ts,
                last_ts=result.last_ts,
                checksum=result.checksum,
                available_at=_iso(max(row["available_at"] for row in day_rows)),
                revision=revision,
                status="partial" if source_partial else _coverage_status(day_value, now=now),
            )
        written_per_interval.append(total)
    return written_per_interval


def ensure_interval_history(
    *,
    instrument_ids: Iterable[str] | None,
    start_day: date,
    end_day: date,
    interval_min: int,
    now: datetime | None = None,
) -> dict[str, int]:
    """Materialise ``interval_min`` from stored 1-minute bars, no network.

    Instruments whose target interval already exists are skipped. The result
    maps instrument id → bars written at the requested interval.
    """
    settings = get_settings()
    store = BarStore(settings.parquet_root)
    market_db = get_databases().market
    moment = now or utc_now()
    ids = list(instrument_ids) if instrument_ids else []
    if not ids:
        partitions = store.list_partitions(interval_min=1)
        ids = sorted({path.parents[1].name.split("=", 1)[1] for path in partitions})
    written: dict[str, int] = {}
    for instrument_id in ids:
        if _coverage_has_bars(market_db, instrument_id, interval_min, start_day, end_day):
            continue
        existing = store.read_bars(
            instrument_id, interval_min, start_day=start_day, end_day=end_day
        )
        if existing.height > 0:
            continue
        has_source = _coverage_has_bars(market_db, instrument_id, 1, start_day, end_day)
        if not has_source:
            source = store.read_bars(instrument_id, 1, start_day=start_day, end_day=end_day)
            if source.height == 0:
                continue
        results = _aggregate_stored_intervals(
            market_db,
            store=store,
            instrument_id=instrument_id,
            start_day=start_day,
            end_day=end_day,
            intervals=[interval_min],
            now=moment,
        )
        written[instrument_id] = sum(results)
    return written


def _coverage_has_bars(
    market_db: Database,
    instrument_id: str,
    interval_min: int,
    start_day: date,
    end_day: date,
) -> bool:
    """True when coverage metadata confirms stored bars for the interval window."""
    try:
        rows = market_db.scalar(
            "SELECT COUNT(*) FROM bar_coverage WHERE instrument_id=? AND interval_min=?"
            " AND day>=? AND day<=? AND bar_count>0",
            (
                instrument_id,
                int(interval_min),
                start_day.isoformat(),
                end_day.isoformat(),
            ),
        )
    except Exception:  # noqa: BLE001 - missing metadata falls back to reads
        return False
    return bool(rows)


def _group_by_session_day(rows: list[dict[str, Any]]) -> dict[date, list[dict[str, Any]]]:
    grouped: dict[date, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(utc_to_session_date(row["ts"]), []).append(row)
    return grouped


def _coverage_status(day: date, *, now: datetime) -> str:
    """``partial`` while the session is still trading, ``complete`` afterwards."""
    last_end = datetime.combine(day, SESSIONS[-1].end, tzinfo=MSK).astimezone(UTC)
    return "partial" if now < last_end + DEFAULT_SOURCE_DELAY else "complete"


def _next_revision(market_db: Database, instrument_id: str, interval_min: int, day: date) -> int:
    value = market_db.scalar(
        "SELECT revision FROM bar_coverage WHERE instrument_id=? AND interval_min=? AND day=?",
        (instrument_id, interval_min, day.isoformat()),
    )
    return int(value or 0) + 1


def _record_coverage(
    market_db: Database,
    *,
    instrument_id: str,
    interval_min: int,
    day: date,
    rows: int,
    first_ts: str | None,
    last_ts: str | None,
    checksum: str | None,
    available_at: str | None,
    status: str,
    revision: int | None = None,
) -> None:
    now_iso = to_iso(utc_now())
    market_db.execute(
        """
        INSERT INTO bar_coverage(instrument_id, interval_min, day, bar_count, first_ts, last_ts,
                                 revision, source, available_at, status, checksum, updated_at)
        VALUES(?,?,?,?,?,?,?,'moex-iss',?,?,?,?)
        ON CONFLICT(instrument_id, interval_min, day) DO UPDATE SET
            bar_count=excluded.bar_count,
            first_ts=excluded.first_ts,
            last_ts=excluded.last_ts,
            revision=excluded.revision,
            available_at=excluded.available_at,
            status=excluded.status,
            checksum=excluded.checksum,
            updated_at=excluded.updated_at
        """,
        (
            instrument_id,
            interval_min,
            day.isoformat(),
            rows,
            first_ts,
            last_ts,
            revision if revision is not None else 1,
            available_at,
            status,
            checksum,
            now_iso,
        ),
    )


def _finish_sync_run(
    market_db: Database,
    *,
    sync_id: str,
    status: str,
    written: int,
    gaps: int,
    failures: list[dict[str, Any]],
    detail: dict[str, Any],
) -> None:
    market_db.execute(
        "UPDATE sync_runs SET status=?, bars_written=?, gaps_found=?, failures=?,"
        " finished_at=?, error=?, detail=? WHERE sync_id=?",
        (
            status,
            written,
            gaps,
            json.dumps(failures, ensure_ascii=False, default=str),
            to_iso(utc_now()),
            None if not failures else f"{len(failures)} инструмент(ов) с ошибкой",
            json.dumps(detail, ensure_ascii=False, default=str),
            sync_id,
        ),
    )


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def _parse_day(value: Any, *, field: str) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError as exc:
        raise ValidationError(
            f"invalid ISO date {value!r}",
            code="invalid_date",
            field_errors=[_fe(field, "ожидалась дата вида YYYY-MM-DD")],
        ) from exc


def _as_float(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return parsed if _finite(parsed) else 0.0


def _finite(value: float) -> bool:
    return value == value and value not in (float("inf"), float("-inf"))


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return to_iso(value)
    return str(value)


def coverage_checksum(parts: Iterable[str | None]) -> str | None:
    """Stable checksum over per-partition checksums (audit helper)."""
    materialized = [part for part in parts if part]
    if not materialized:
        return None
    return content_hash("|".join(materialized), length=32)


def _fe(field: str, message: str, code: str = "invalid") -> FieldError:
    """Build one ``FieldError`` (keeps validation blocks readable)."""
    return FieldError(field=field, message=message, code=code)


__all__ = [
    "BAR_FIELDS",
    "DEFAULT_WINDOW_DAYS",
    "SKIPPABLE_COVERAGE",
    "TRADABLE_STATUSES",
    "FetchOutcome",
    "InstrumentTarget",
    "SyncRequest",
    "coverage_checksum",
    "normalise_rows",
    "run_data_sync",
]

# ``BAR_SCHEMA`` documents the storage contract this module fills.
_ = BAR_SCHEMA
