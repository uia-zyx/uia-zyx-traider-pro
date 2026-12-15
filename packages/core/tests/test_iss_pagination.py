"""Regression: ISS paginates candles by ROW OFFSET, not by page number.

The original bug advanced ``start`` by 1 per page, so every request returned a
one-row-shifted window of the first 500 rows. That "looked" like data but
silently dropped everything after row 500, so a multi-day sync produced 0 usable
bars (all rows fell on the wrong session day) while reporting success.

These tests are offline: a fake transport returns pages whose first row encodes
the offset, so any wrong increment is caught immediately.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from traider.market.iss import CANDLES_PAGE_SIZE, MoexClient

START = datetime(2024, 5, 6, 0, 0, tzinfo=UTC)
END = datetime(2024, 5, 8, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _settings(data_dir):
    """Every MoexClient construction reads settings, which creates data dirs."""
    return data_dir


def _page_payload(offset: int, total_rows: int) -> dict:
    rows = []
    for index in range(offset, min(offset + CANDLES_PAGE_SIZE, total_rows)):
        moment = (START + timedelta(minutes=index)).strftime("%Y-%m-%d %H:%M:%S")
        rows.append([100 + index, 101 + index, 99 + index, 100.5 + index, 1000.0, 10, moment, moment])
    return {
        "candles": {
            "columns": ["open", "close", "high", "low", "value", "volume", "begin", "end"],
            "data": rows,
        }
    }


def _client(seen: list[int], total_rows: int = 1200) -> MoexClient:
    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("start", "0"))
        seen.append(offset)
        return httpx.Response(200, json=_page_payload(offset, total_rows))

    return MoexClient(transport=httpx.MockTransport(handler))


def test_iter_candles_advances_by_row_offset() -> None:
    seen: list[int] = []
    client = _client(seen)
    pages = client.iter_candles("SBER", start=START, end=END, max_pages=10)

    assert seen == [0, 500, 1000], f"expected row offsets, got {seen}"
    assert [len(page.rows) for page in pages] == [500, 500, 200]
    begins = [page.rows[0]["begin"] for page in pages]
    assert len(set(begins)) == 3, "pages must not overlap"


def test_sync_fetch_advances_by_row_offset() -> None:
    from traider.market.sync import _fetch_instrument, InstrumentTarget

    seen: list[int] = []
    client = _client(seen)
    target = InstrumentTarget(instrument_id="inst_TEST", secid="SBER", board="TQBR")
    outcome = _fetch_instrument(
        client,
        target,
        start_day=START.date(),
        end_day=END.date(),
        max_pages=10,
        source_delay=timedelta(seconds=0),
        now=END,
    )

    assert seen == [0, 500, 1000], f"expected row offsets, got {seen}"
    assert len(outcome.rows) > 0, "sync must produce bars, not an empty outcome"
    # Monotonic and de-duplicated timestamps: a sliding window would repeat rows.
    stamps = [row["ts"] for row in outcome.rows]
    assert stamps == sorted(stamps)
    assert len(set(stamps)) == len(stamps)


def test_short_page_stops_pagination() -> None:
    """A page shorter than the page size means the window is exhausted."""
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("start", "0"))
        seen.append(offset)
        return httpx.Response(200, json=_page_payload(offset, total_rows=120))

    client = MoexClient(transport=httpx.MockTransport(handler))
    pages = client.iter_candles("SBER", start=START, end=END, max_pages=10)
    assert seen == [0]
    assert len(pages) == 1 and len(pages[0].rows) == 120


def test_page_size_constant_matches_iss_contract() -> None:
    assert CANDLES_PAGE_SIZE == 500
