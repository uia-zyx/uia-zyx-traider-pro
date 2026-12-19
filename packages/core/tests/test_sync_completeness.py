"""History completeness: the page budget must never decide how much data exists.

The audit defect this file pins: a one-year 1-minute download needs ~240 ISS
pages, the client stopped at its page budget, and :func:`_persist_instrument`
then recorded every day that had no rows as ``empty``. ``empty`` (like
``complete``) is skippable, so those days were never fetched again — the history
had an invisible hole that no later sync could fill.

Two guarantees are checked here, both offline:

1. a truncated range leaves the unread days *unrecorded* rather than ``empty``,
   so the next sync genuinely retries them;
2. long windows are requested month by month, so the page budget is never the
   reason a window is truncated in the first place.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from traider.db import get_databases
from traider.market.sync import (
    FetchOutcome,
    InstrumentTarget,
    SyncRequest,
    _coverage_settled,
    _fetch_instrument,
    _fetch_range,
    _month_chunks,
    _persist_instrument,
)
from traider.datastore import BarStore

TARGET = InstrumentTarget(instrument_id="inst_test", secid="SBER", board="TQBR")


def _bars(day: date, count: int = 3) -> list[dict[str, Any]]:
    """A few causal 1-minute bars on ``day`` (Moscow session)."""
    opened = datetime(day.year, day.month, day.day, 7, 0, tzinfo=UTC)  # 10:00 MSK
    rows: list[dict[str, Any]] = []
    for index in range(count):
        started = opened + timedelta(minutes=index)
        rows.append(
            {
                "ts": started,
                "available_at": started + timedelta(minutes=1) + timedelta(seconds=60),
                "open": 100.0 + index,
                "high": 101.0 + index,
                "low": 99.0 + index,
                "close": 100.5 + index,
                "volume": 1000.0,
                "value": 100_000.0,
            }
        )
    return rows


def test_month_chunks_split_a_year_without_gaps_or_overlap() -> None:
    chunks = _month_chunks(date(2024, 5, 15), date(2025, 4, 30))
    assert chunks[0] == (date(2024, 5, 15), date(2024, 5, 31))
    assert chunks[-1] == (date(2025, 4, 1), date(2025, 4, 30))
    for (_, previous_end), (next_start, _) in zip(chunks, chunks[1:]):
        assert next_start == previous_end + timedelta(days=1), "no gap, no overlap"
    covered = sum((end - start).days + 1 for start, end in chunks)
    assert covered == (date(2025, 4, 30) - date(2024, 5, 15)).days + 1


def _store(tmp_path) -> BarStore:
    return BarStore(tmp_path / "parquet")


def test_truncated_download_does_not_mark_unread_days_as_empty(tmp_path, data_dir) -> None:
    """The regression: a page-limited read must leave the rest fetchable."""
    database = get_databases()
    market_db = database.market
    store = _store(tmp_path)
    start, end = date(2024, 6, 3), date(2024, 6, 7)
    # Only the first day actually arrived; the rest were never read.
    outcome = FetchOutcome(target=TARGET, rows=_bars(start, count=30), truncated=True)
    written, gaps = _persist_instrument(
        market_db,
        store=store,
        target=TARGET,
        rows=outcome.rows,
        interval_min=15,
        start_day=start,
        end_day=end,
        now=datetime(2024, 7, 1, tzinfo=UTC),
        truncated=outcome.truncated,
    )
    assert written > 0
    assert gaps == 4
    # The last observed day may also be incomplete, including derived bars.
    for interval in (1, 15):
        assert not _coverage_settled(market_db, TARGET.instrument_id, interval, start)
        row = market_db.query_one(
            "SELECT status FROM bar_coverage WHERE instrument_id=? AND interval_min=? AND day=?",
            (TARGET.instrument_id, interval, start.isoformat()),
        )
        assert row and row["status"] == "partial"
    for day in (date(2024, 6, 4), date(2024, 6, 5), date(2024, 6, 7)):
        assert not _coverage_settled(market_db, TARGET.instrument_id, 1, day), (
            "an unread day must stay fetchable, not be recorded as empty"
        )
        assert not _coverage_settled(market_db, TARGET.instrument_id, 15, day)


def test_a_genuinely_empty_day_is_recorded_and_skippable(tmp_path, data_dir) -> None:
    """An untruncated read may still conclude that a day really is empty."""
    market_db = get_databases().market
    store = _store(tmp_path)
    start, end = date(2024, 6, 3), date(2024, 6, 9)
    _persist_instrument(
        market_db,
        store=store,
        target=TARGET,
        rows=_bars(start),
        interval_min=15,
        start_day=start,
        end_day=end,
        now=datetime(2024, 7, 1, tzinfo=UTC),
        truncated=False,
    )
    # 2024-06-08/09 are a weekend: empty for real, and skippable.
    assert _coverage_settled(market_db, TARGET.instrument_id, 1, date(2024, 6, 8))
    assert _coverage_settled(market_db, TARGET.instrument_id, 1, date(2024, 6, 9))


def test_sync_request_keeps_the_page_budget_explicit() -> None:
    parsed = SyncRequest.parse(
        {"start_day": "2024-05-01", "end_day": "2025-04-30", "max_pages": 200}
    )
    assert parsed.max_pages == 200
    assert parsed.start_day == date(2024, 5, 1)
    assert parsed.end_day == date(2025, 4, 30)


class _FakeClient:
    """Serves full pages forever, recording the ranges that were requested."""

    def __init__(self, rows_per_page: int) -> None:
        self.rows_per_page = rows_per_page
        self.requests: list[tuple[datetime, datetime]] = []

    def fetch_candles_page(self, _secid, *, board, interval, start, end, start_page):  # noqa: ANN001
        self.requests.append((start, end))
        rows = [
            {
                "begin": "2024-06-03 10:00:00",
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 10.0,
                "value": 1000.0,
            }
        ] * self.rows_per_page
        return type("Page", (), {"rows": rows})()


def test_page_budget_exhaustion_is_reported_as_truncated() -> None:
    client = _FakeClient(rows_per_page=500)
    rows, truncated = _fetch_range(
        client, TARGET, start_day=date(2024, 6, 3), end_day=date(2024, 6, 30), max_pages=3
    )
    assert len(rows) == 1500
    assert truncated is True, "a full last page means the budget ran out, not the data"


def test_a_short_page_means_the_range_was_read_completely() -> None:
    client = _FakeClient(rows_per_page=7)
    rows, truncated = _fetch_range(
        client, TARGET, start_day=date(2024, 6, 3), end_day=date(2024, 6, 30), max_pages=10
    )
    assert len(rows) == 7
    assert truncated is False


def test_a_year_is_requested_month_by_month() -> None:
    client = _FakeClient(rows_per_page=1)
    _fetch_instrument(
        client,
        TARGET,
        start_day=date(2024, 5, 1),
        end_day=date(2024, 7, 31),
        max_pages=200,
        source_delay=timedelta(seconds=60),
        now=datetime(2024, 8, 1, tzinfo=UTC),
    )
    assert len(client.requests) == 3, "one request per calendar month"


def test_up_to_date_sync_still_measures_the_manifest(data_dir) -> None:
    """A dataset over already-stored history must not stay empty forever."""
    import json as _json

    from traider.config import get_settings
    from traider.market.sync import _refresh_manifest

    database = get_databases()
    store = BarStore(get_settings().parquet_root)
    store.write_bars("inst_cached", 15, _bars(date(2024, 6, 3)))
    database.models.execute(
        "INSERT OR REPLACE INTO dataset_manifests(manifest_id, name, symbol, source,"
        " interval_min, start_at, end_at, instruments, bar_count, content_hash, quality,"
        " coverage, availability, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "ds_cached",
            "кэш",
            "",
            "moex-iss",
            15,
            "2024-06-01T00:00:00Z",
            "2024-06-30T23:59:59Z",
            _json.dumps(["inst_cached"]),
            0,
            "",
            "{}",
            "{}",
            "unverified",
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:00Z",
        ),
    )
    parsed = SyncRequest.parse(
        {"start_day": "2024-06-01", "end_day": "2024-06-30", "interval_min": 15}
    )
    _refresh_manifest(
        "ds_cached",
        parsed=parsed,
        detail={"status": "up_to_date", "per_instrument": [{"instrument_id": "inst_cached"}]},
    )
    row = database.models.query_one(
        "SELECT bar_count, start_at, end_at FROM dataset_manifests WHERE manifest_id=?",
        ("ds_cached",),
    )
    assert int(row["bar_count"]) == 3, "the stored bars must be counted"
    assert str(row["start_at"]).startswith("2024-06-03")
