"""MOEX market data: ISS client, discovery, history sync, resampling.

Importing the package registers the ``market_discovery`` and ``data_sync`` job
handlers (idempotent — the same key is simply overwritten). It never imports
:mod:`traider.routers`: routers depend on the market layer, never the reverse.

Live ISS facts this package encodes (verified against the real API):

* candle intervals served by ISS are ``1, 10, 60, 24, 7, 31`` only — a
  5-minute series does **not** exist upstream and is always aggregated locally;
* candle ``begin``/``end`` are Moscow wall clock without an offset;
* pages are 500 rows and are advanced with the ``start`` offset (no cursor block).
"""

from __future__ import annotations

from ..jobs import register_handler
from .auto_refresh import (
    CATALOG_MAX_AGE,
    DEFAULT_SYNC_INTERVAL,
    MAX_INSTRUMENTS_PER_SYNC,
    last_closed_bar_at,
    pending_bar_sync,
    refresh_status,
    should_refresh_market,
)
from .discovery import CATALOG_STATE_KEY, DEFAULT_BOARDS, run_discovery
from .iss import (
    AGGREGATION_SOURCE_INTERVAL,
    DOCUMENTED_INTERVAL_PARAMS,
    ROUTES,
    SUPPORTED_INTERVALS,
    MoexClient,
    rows_to_dicts,
)
from .resample import (
    DEFAULT_SOURCE_DELAY,
    VALID_INTERVALS,
    parse_iss_timestamp,
    resample,
    session_of,
    validate_interval,
)
from .sync import BAR_FIELDS, SyncRequest, run_data_sync

MARKET_JOB_KINDS: tuple[str, ...] = ("market_discovery", "data_sync")


def _register_handlers() -> None:
    register_handler("market_discovery", run_discovery)
    register_handler("data_sync", run_data_sync)


_register_handlers()

__all__ = [
    "AGGREGATION_SOURCE_INTERVAL",
    "BAR_FIELDS",
    "CATALOG_MAX_AGE",
    "CATALOG_STATE_KEY",
    "DEFAULT_BOARDS",
    "DEFAULT_SOURCE_DELAY",
    "DEFAULT_SYNC_INTERVAL",
    "DOCUMENTED_INTERVAL_PARAMS",
    "MARKET_JOB_KINDS",
    "MAX_INSTRUMENTS_PER_SYNC",
    "MoexClient",
    "ROUTES",
    "SUPPORTED_INTERVALS",
    "SyncRequest",
    "VALID_INTERVALS",
    "last_closed_bar_at",
    "parse_iss_timestamp",
    "pending_bar_sync",
    "refresh_status",
    "resample",
    "rows_to_dicts",
    "run_data_sync",
    "run_discovery",
    "session_of",
    "should_refresh_market",
    "validate_interval",
]
