"""MOEX ISS client.

Endpoint paths are *verified against the live API at build time* (see
``tests/test_moex_live.py``), never assumed. The client is deliberately narrow:

* no arbitrary URLs from the user — only the documented ISS routes with
  validated path segments (``secid``/``board`` are whitelisted by pattern);
* ``httpx`` with timeouts, bounded concurrency and ``tenacity`` exponential
  backoff honouring ``Retry-After``;
* every response records the fetch time so ``available_at`` is real and not
  guessed from the candle timestamp.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from ..config import get_settings
from ..errors import ProviderUnavailableError, ValidationError
from ..timeutil import utc_now

_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9._-]{1,40}$")

#: Candidate routes; each is exercised by the live test and degrades to a
#: structured 503 instead of pretending data exists.
ROUTES = {
    "securities": "/iss/engines/{engine}/markets/{market}/boards/{board}/securities.json",
    "marketdata": "/iss/engines/{engine}/markets/{market}/boards/{board}/securities.json",
    "candles": (
        "/iss/engines/{engine}/markets/{market}/boards/{board}/securities/{secid}/candles.json"
    ),
    "boards": "/iss/engines/{engine}/markets/{market}/boards.json",
}

#: ISS returns at most this many candle rows per response and paginates with a
#: **row offset** in the ``start`` parameter (there is no cursor block). Advancing
#: that offset by one — as if it were a page number — produces a sliding one-row
#: window that looks like data but never progresses past the first page. That is
#: a silent data-loss bug, so the page size is a named constant used by every
#: pagination loop.
CANDLES_PAGE_SIZE = 500

#: ISS accepts these intervals (minutes) for candles; 1/10/60/24 are native,
#: everything else is aggregated locally by the resampler.
SUPPORTED_INTERVALS = (1, 10, 60, 24)
DOCUMENTED_INTERVAL_PARAMS = {1: 1, 10: 10, 60: 60, 24: 24}

#: Session 1 = morning, 2 = main (documented ISS parameter ``candles.session``).
#: Requested intervals 5..360 are built locally from the 1-minute series so no
#: night bars are ever glued together across sessions.
AGGREGATION_SOURCE_INTERVAL = 1


def _check_segment(value: str, *, name: str) -> str:
    if not _SAFE_SEGMENT.match(value):
        raise ValidationError(
            f"invalid {name}",
            field_errors=[
                {"field": name, "message": "invalid identifier", "code": "invalid"}
            ],  # type: ignore[list-item]
        )
    return value


@dataclass(frozen=True, slots=True)
class FetchWindow:
    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("window bounds must be timezone-aware")
        if self.end < self.start:
            raise ValueError("end must not precede start")


@dataclass(frozen=True, slots=True)
class CandlesPage:
    rows: tuple[dict[str, Any], ...]
    columns: tuple[str, ...]
    fetched_at: datetime
    total_pages: int
    page: int


class MoexClient:
    """Thin, strict ISS wrapper."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout_s: float | None = None,
        max_retries: int | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.moex_base_url).rstrip("/")
        self.timeout_s = timeout_s if timeout_s is not None else settings.moex_request_timeout_s
        self.max_retries = max_retries if max_retries is not None else settings.moex_max_retries
        self._transport = transport

    # -- low level ---------------------------------------------------------
    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(self.timeout_s),
            headers={
                "User-Agent": "traider-pro/0.1 (local research; contact: local)",
                "Accept": "application/json",
            },
            transport=self._transport,
            follow_redirects=False,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
        )

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        attempt = 0
        last_error: Exception | None = None
        while attempt <= self.max_retries:
            try:
                with self._client() as client:
                    response = client.get(path, params=params)
                if response.status_code == 429 or 500 <= response.status_code < 600:
                    retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
                    delay = retry_after if retry_after is not None else min(8.0, 0.5 * (2**attempt))
                    last_error = ProviderUnavailableError(
                        f"MOEX ISS returned {response.status_code}",
                        code="moex_unavailable",
                        details={"status": response.status_code, "path": path},
                    )
                    if attempt >= self.max_retries:
                        break
                    time.sleep(delay)
                    attempt += 1
                    continue
                if response.status_code == 404:
                    raise ProviderUnavailableError(
                        "MOEX ISS route or security not found",
                        code="moex_not_found",
                        details={"path": path, "params": params},
                    )
                response.raise_for_status()
                return response.json()
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    break
                time.sleep(min(8.0, 0.5 * (2**attempt)))
                attempt += 1
        raise ProviderUnavailableError(
            "MOEX ISS is unavailable",
            code="moex_unavailable",
            details={"reason": str(last_error) if last_error else "unknown"},
        )

    # -- catalog -----------------------------------------------------------
    def fetch_securities(
        self, *, board: str = "TQBR", engine: str = "stock", market: str = "shares"
    ) -> dict[str, Any]:
        board = _check_segment(board, name="board")
        engine = _check_segment(engine, name="engine")
        market = _check_segment(market, name="market")
        path = ROUTES["securities"].format(engine=engine, market=market, board=board)
        payload = self._get(path, params={"iss.meta": "off"})
        return _extract_block(payload, "securities")

    def fetch_boards(self, *, engine: str = "stock", market: str = "shares") -> dict[str, Any]:
        engine = _check_segment(engine, name="engine")
        market = _check_segment(market, name="market")
        path = ROUTES["boards"].format(engine=engine, market=market)
        return _extract_block(self._get(path, params={"iss.meta": "off"}), "boards")

    def fetch_marketdata(
        self, *, board: str = "TQBR", engine: str = "stock", market: str = "shares"
    ) -> dict[str, Any]:
        """One bulk request with current trading data for the whole board.

        ``VALTODAY`` gives the day's turnover in roubles: the cheapest honest
        liquidity filter the ISS API exposes for the entire catalogue.
        """
        board = _check_segment(board, name="board")
        engine = _check_segment(engine, name="engine")
        market = _check_segment(market, name="market")
        path = ROUTES["marketdata"].format(engine=engine, market=market, board=board)
        payload = self._get(path, params={"iss.meta": "off", "iss.only": "marketdata"})
        return _extract_block(payload, "marketdata")

    def fetch_candles_page(
        self,
        secid: str,
        *,
        board: str = "TQBR",
        engine: str = "stock",
        market: str = "shares",
        interval: int = 1,
        start: datetime | None = None,
        end: datetime | None = None,
        start_page: int = 0,
    ) -> CandlesPage:
        if interval not in DOCUMENTED_INTERVAL_PARAMS:
            raise ValidationError(
                f"ISS does not serve interval {interval}; supported: {sorted(DOCUMENTED_INTERVAL_PARAMS)}",
                code="unsupported_interval",
                field_errors=[
                    {
                        "field": "interval",
                        "message": "unsupported by source",
                        "code": "unsupported",
                    }  # type: ignore[list-item]
                ],
            )
        secid = _check_segment(secid, name="secid")
        board = _check_segment(board, name="board")
        path = ROUTES["candles"].format(engine=engine, market=market, board=board, secid=secid)
        params: dict[str, Any] = {
            "iss.meta": "off",
            "interval": DOCUMENTED_INTERVAL_PARAMS[interval],
            "start": start_page,
        }
        if start is not None:
            params["from"] = start.astimezone(UTC).date().isoformat()
        if end is not None:
            params["till"] = end.astimezone(UTC).date().isoformat()

        payload = self._get(path, params=params)
        block = _extract_block(payload, "candles")
        rows = block.get("data", []) or []
        columns = tuple(block.get("columns", []) or [])
        cursor = _extract_block(payload, "candles.cursor")
        total_pages = 1
        if cursor.get("data"):
            header = dict(zip(cursor.get("columns", []), cursor["data"][0], strict=False))
            total_pages = int(header.get("TOTAL", 1) or 1)
        records = tuple(dict(zip(columns, row, strict=False)) for row in rows)
        return CandlesPage(
            rows=records,
            columns=columns,
            fetched_at=utc_now(),
            total_pages=total_pages,
            page=start_page,
        )

    def iter_candles(
        self,
        secid: str,
        *,
        board: str = "TQBR",
        interval: int = 1,
        start: datetime,
        end: datetime,
        max_pages: int = 200,
    ) -> list[CandlesPage]:
        """Page through candles by advancing the ``start`` row offset."""
        pages: list[CandlesPage] = []
        page_index = 0
        offset = 0
        while page_index < max_pages:
            page = self.fetch_candles_page(
                secid,
                board=board,
                interval=interval,
                start=start,
                end=end,
                start_page=offset,
            )
            pages.append(page)
            if not page.rows:
                break
            if len(page.rows) < CANDLES_PAGE_SIZE:
                break
            page_index += 1
            offset += CANDLES_PAGE_SIZE
            time.sleep(0.05)  # be polite to ISS
        return pages


def _extract_block(payload: dict[str, Any], name: str) -> dict[str, Any]:
    block = payload.get(name)
    if not isinstance(block, dict):
        return {"columns": [], "data": []}
    return block


def _retry_after_seconds(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        return max(0.0, min(60.0, float(raw)))
    except ValueError:
        return None


def rows_to_dicts(block: dict[str, Any]) -> list[dict[str, Any]]:
    columns = block.get("columns") or []
    data = block.get("data") or []
    return [dict(zip(columns, row, strict=False)) for row in data]
