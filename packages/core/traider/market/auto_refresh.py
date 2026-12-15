"""Auto-refresh decisions (no side effects, no job submission).

The durable scheduler in :mod:`traider.schedules_default` asks these helpers a
question and then submits the job itself. Keeping the decision pure makes it
testable without a running dispatcher and keeps the "who submits jobs" rule in
one place.

Time model
----------
MOEX main sessions are expressed in Moscow wall-clock time
(:data:`traider.market.resample.SESSIONS`). A bar is *usable* only after it has
closed **and** the documented source delay has elapsed, so every boundary here
is computed as ``bar_close + delay``. Weekend days are skipped; the exchange
holiday calendar is not modelled, which is why a "gap" only ever produces an
*optional* sync request (a holiday simply returns no bars).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from ..config import get_settings
from ..db import Database, get_databases
from ..timeutil import MSK, to_iso, utc_now, utc_to_session_date
from .discovery import catalog_updated_at, read_catalog_state
from .resample import DEFAULT_SOURCE_DELAY, SESSIONS, SessionWindow

#: Catalog freshness threshold for a discovery refresh.
CATALOG_MAX_AGE = timedelta(hours=6)

#: Product interval kept continuously fresh by the scheduler.
DEFAULT_SYNC_INTERVAL = 5

#: Upper bound of instruments placed into one ``data_sync`` request, so the
#: scheduled job stays short and the heavy slot is not hogged.
MAX_INSTRUMENTS_PER_SYNC = 50

#: How many calendar days back a missing session is looked for.
LOOKBACK_DAYS = 10

#: ``bar_coverage.status`` values that mean "this day is already stored".
_SETTLED_STATUSES = ("complete",)


def should_refresh_market(
    *, market_db: Database | None = None, now: datetime | None = None, max_age: timedelta = CATALOG_MAX_AGE
) -> bool:
    """``True`` when the instrument catalog is missing or older than ``max_age``."""
    db = market_db or get_databases().market
    moment = now or utc_now()

    total = int(db.scalar("SELECT COUNT(*) FROM instruments") or 0)
    if total == 0:
        return True

    updated = catalog_updated_at(db)
    if updated is None:
        # Catalog rows exist but no run recorded a watermark (e.g. seeded by an
        # older version): refresh once rather than trusting an unknown age.
        return True
    return (moment - updated) >= max_age


def pending_bar_sync(
    *,
    market_db: Database | None = None,
    now: datetime | None = None,
    interval_min: int = DEFAULT_SYNC_INTERVAL,
    max_instruments: int = MAX_INSTRUMENTS_PER_SYNC,
) -> dict[str, Any] | None:
    """Build a ``data_sync`` request for the newest day with missing coverage.

    Returns ``None`` when there is nothing to do: an empty catalog, no closed
    bar yet, or every tradable instrument already has settled coverage for the
    target session date. It never submits a job.
    """
    db = market_db or get_databases().market
    moment = now or utc_now()
    if int(db.scalar("SELECT COUNT(*) FROM instruments") or 0) == 0:
        return None

    last_close = last_closed_bar_at(interval_min, now=moment)
    session_day = utc_to_session_date(last_close)
    candidate_days = _candidate_days(session_day, moment)

    targets = _tradable_instruments(db)
    if not targets:
        return None

    for day in candidate_days:
        settled = _settled_instruments(db, interval_min=interval_min, day=day)
        missing = [instrument_id for instrument_id in targets if instrument_id not in settled]
        if not missing:
            continue
        if day == session_day and not _day_pair_closed(moment, day):
            # The session is still running: a sync now would only re-download
            # the same partial day. Wait for the close instead.
            return None
        return {
            "interval_min": interval_min,
            "start_day": day.isoformat(),
            "end_day": day.isoformat(),
            "instrument_ids": missing[: max(1, max_instruments)],
            "force": False,
            "reason": (
                f"Нет данных за {day.isoformat()} по {len(missing)} инструмент(ам); "
                "догрузка свечей MOEX ISS"
            ),
            "trigger": "schedule",
            "source_interval_min": 1,
        }
    return None


def last_closed_bar_at(
    interval_min: int,
    *,
    now: datetime | None = None,
    source_delay: timedelta = DEFAULT_SOURCE_DELAY,
) -> datetime:
    """UTC close time of the most recent bar that is already usable.

    "Usable" means ``bar_close + source_delay <= now``. Weekend sessions are
    skipped; exchange holidays are not modelled, so on a holiday this returns
    the previous trading weekday's last close (which is exactly what a
    conservative scheduler should do).
    """
    if interval_min <= 0:
        raise ValueError("interval_min must be positive")
    moment = now or utc_now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    local_day = utc_to_session_date(moment)

    for back in range(0, LOOKBACK_DAYS + 5):
        day = local_day - timedelta(days=back)
        if day.weekday() >= 5:  # MOEX does not trade on Saturday/Sunday
            continue
        for session in reversed(SESSIONS):
            close_at = _last_close_in_session(day, session, interval_min, moment, source_delay)
            if close_at is not None:
                return close_at
    # Defensive: with a 15-day lookback a weekday always exists.
    return (moment - timedelta(minutes=interval_min)).replace(second=0, microsecond=0)


def refresh_status(*, market_db: Database | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Read-only freshness snapshot used by ``GET /api/v1/market/status``."""
    db = market_db or get_databases().market
    moment = now or utc_now()
    state = read_catalog_state(db)
    updated = catalog_updated_at(db)
    instruments = int(db.scalar("SELECT COUNT(*) FROM instruments") or 0)
    last_close = last_closed_bar_at(DEFAULT_SYNC_INTERVAL, now=moment)
    age_seconds = int((moment - updated).total_seconds()) if updated else None

    reasons: list[str] = []
    if instruments == 0:
        reasons.append("Справочник инструментов пуст: нажмите «Обновить рынок»")
    if updated is None:
        reasons.append("Обновление справочника ещё не выполнялось")
    elif age_seconds is not None and age_seconds >= int(CATALOG_MAX_AGE.total_seconds()):
        reasons.append("Справочник устарел: данные старше 6 часов")

    coverage = _coverage_snapshot(db, moment=moment)
    return {
        "status": "stale" if reasons else "ok",
        "catalog": {
            "instruments": instruments,
            "updated_at": to_iso(updated),
            "age_seconds": age_seconds,
            "max_age_seconds": int(CATALOG_MAX_AGE.total_seconds()),
            "last_run": state,
        },
        "coverage": coverage,
        "last_closed_bar_at": to_iso(last_close),
        "next_poll_after": to_iso(last_close + timedelta(seconds=int(DEFAULT_SOURCE_DELAY.total_seconds()))),
        "reasons": reasons,
        "source": "moex-iss",
        "source_delay_seconds": int(DEFAULT_SOURCE_DELAY.total_seconds()),
        "auto_refresh_enabled": True,
    }


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _candidate_days(session_day: date, moment: datetime) -> list[date]:
    """Newest-first list of session dates that could still need a sync."""
    days: list[date] = []
    for back in range(LOOKBACK_DAYS):
        day = session_day - timedelta(days=back)
        if day.weekday() >= 5:
            continue
        days.append(day)
        if len(days) >= 3:
            break
    return days


def _day_pair_closed(moment: datetime, day: date) -> bool:
    """``True`` when the latest session of ``day`` has finished."""
    latest = SESSIONS[-1]
    end = datetime.combine(day, latest.end, tzinfo=MSK).astimezone(UTC)
    return moment >= end + DEFAULT_SOURCE_DELAY


def _last_close_in_session(
    day: date,
    session: SessionWindow,
    interval_min: int,
    moment: datetime,
    source_delay: timedelta,
) -> datetime | None:
    start_min = session.start.hour * 60 + session.start.minute
    end_min = session.end.hour * 60 + session.end.minute
    slots = (end_min - start_min) // interval_min
    if slots <= 0:
        return None
    for index in range(slots - 1, -1, -1):
        open_local = datetime.combine(day, time(0, 0), tzinfo=MSK) + timedelta(
            minutes=start_min + index * interval_min
        )
        close_utc = (open_local + timedelta(minutes=interval_min)).astimezone(UTC)
        if close_utc + source_delay <= moment:
            return close_utc
    return None


def _tradable_instruments(db: Database) -> list[str]:
    from .sync import TRADABLE_STATUSES

    placeholders = ",".join("?" for _ in TRADABLE_STATUSES)
    rows = db.query_all(
        "SELECT DISTINCT instrument_id FROM instruments"
        f" WHERE trading_status IN ({placeholders})"  # noqa: S608 - placeholders only
        " ORDER BY instrument_id",
        TRADABLE_STATUSES,
    )
    if rows:
        return [str(row["instrument_id"]) for row in rows]
    rows = db.query_all("SELECT DISTINCT instrument_id FROM instruments ORDER BY instrument_id")
    return [str(row["instrument_id"]) for row in rows]


def _settled_instruments(db: Database, *, interval_min: int, day: date) -> set[str]:
    placeholders = ",".join("?" for _ in _SETTLED_STATUSES)
    rows = db.query_all(
        "SELECT instrument_id FROM bar_coverage"
        f" WHERE interval_min=? AND day=? AND status IN ({placeholders}) AND bar_count > 0",  # noqa: S608
        (interval_min, day.isoformat(), *_SETTLED_STATUSES),
    )
    return {str(row["instrument_id"]) for row in rows}


def _coverage_snapshot(db: Database, *, moment: datetime) -> dict[str, Any]:
    row = db.query_one(
        "SELECT COUNT(*) AS partitions, COALESCE(SUM(bar_count),0) AS bars,"
        " MIN(day) AS first_day, MAX(day) AS last_day, MAX(updated_at) AS updated_at"
        " FROM bar_coverage WHERE interval_min=1"
    )
    settings = get_settings()
    store_paths = list((settings.parquet_root / "bars").glob("interval=*/instrument_id=*/date=*"))
    return {
        "partitions": int(row["partitions"] or 0) if row is not None else 0,
        "bars": int(row["bars"] or 0) if row is not None else 0,
        "first_day": row["first_day"] if row is not None else None,
        "last_day": row["last_day"] if row is not None else None,
        "updated_at": row["updated_at"] if row is not None else None,
        "parquet_partitions": len(store_paths),
        "checked_at": to_iso(moment),
    }


__all__ = [
    "CATALOG_MAX_AGE",
    "DEFAULT_SYNC_INTERVAL",
    "MAX_INSTRUMENTS_PER_SYNC",
    "last_closed_bar_at",
    "pending_bar_sync",
    "refresh_status",
    "should_refresh_market",
]
