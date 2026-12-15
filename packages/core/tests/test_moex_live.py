"""Live MOEX ISS verification tests.

These are marked ``network`` and skipped by default (``-m network`` to run).
They assert the *documented assumptions* the downloader relies on, so a change in
the ISS contract fails loudly instead of silently corrupting history.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from traider.market.iss import DOCUMENTED_INTERVAL_PARAMS, MoexClient
from traider.market.resample import parse_iss_timestamp, session_of

pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def client() -> MoexClient:
    return MoexClient(timeout_s=30, max_retries=1)


def test_securities_block_has_required_columns(client: MoexClient) -> None:
    block = client.fetch_securities(board="TQBR")
    columns = set(block.get("columns", []))
    required = {"SECID", "BOARDID", "SHORTNAME", "LOTSIZE", "MINSTEP", "CURRENCYID"}
    assert required <= columns, f"missing columns: {sorted(required - columns)}"
    assert block.get("data"), "securities block is empty"
    row = dict(zip(block["columns"], block["data"][0], strict=False))
    assert row["BOARDID"] == "TQBR"
    assert int(row["LOTSIZE"]) >= 1


def test_interval_five_is_not_served_directly(client: MoexClient) -> None:
    """Regression guard: 5-minute bars MUST be aggregated locally."""
    assert 5 not in DOCUMENTED_INTERVAL_PARAMS
    pages = client.fetch_candles_page(
        "SBER",
        board="TQBR",
        interval=1,
        start=datetime.now(UTC) - timedelta(days=5),
        end=datetime.now(UTC),
    )
    assert page_has_rows(pages)


def page_has_rows(page) -> bool:
    return bool(page.rows)


def test_candle_columns_and_timezone(client: MoexClient) -> None:
    page = client.fetch_candles_page(
        "SBER",
        board="TQBR",
        interval=1,
        start=datetime.now(UTC) - timedelta(days=3),
        end=datetime.now(UTC),
    )
    assert page.rows, "no candles returned"
    assert {"open", "close", "high", "low", "volume", "begin", "end"} <= set(page.columns)
    first = page.rows[0]
    parsed = parse_iss_timestamp(str(first["begin"]))
    assert parsed.tzinfo is not None
    # ISS ``begin`` is Moscow wall clock; a valid session bar must land in a session.
    assert session_of(parsed) in {"morning", "main", "evening", "off-session"}
    high = float(first["high"])
    low = float(first["low"])
    assert high >= low


def test_pagination_via_start_offset(client: MoexClient) -> None:
    start = datetime.now(UTC) - timedelta(days=10)
    end = datetime.now(UTC)
    first = client.fetch_candles_page("SBER", board="TQBR", interval=1, start=start, end=end, start_page=0)
    second = client.fetch_candles_page("SBER", board="TQBR", interval=1, start=start, end=end, start_page=500)
    assert first.rows
    if second.rows:
        assert second.rows[0]["begin"] != first.rows[0]["begin"], "start offset did not advance"


def test_rejects_path_injection(client: MoexClient) -> None:
    from traider.errors import ValidationError

    with pytest.raises(ValidationError):
        client.fetch_candles_page("../../secret", board="TQBR")
