"""Tests for the market data pipeline and the historical screener.

Deliberately **offline**: nothing here touches MOEX ISS. Every test builds its
own bars, so the suite is deterministic and runnable in CI without network.

The properties covered are the ones that would silently corrupt research if
broken:

1. session-aware resampling (never mixes sessions, drops partial bucket tails);
2. ``available_at`` is never earlier than the bar's close;
3. the screener cannot look ahead — a signal on bar ``t`` is executed at the
   open of ``t+1`` and the signal bar's own high/low is never read;
4. scoring weights are fitted on train+validation only, never on test;
5. the tradability filter explains every exclusion instead of dropping rows;
6. the auto-refresh scheduler is inert on an empty database.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from traider.datastore import BarStore
from traider.market.auto_refresh import pending_bar_sync, should_refresh_market
from traider.market.resample import (
    DEFAULT_SOURCE_DELAY,
    parse_iss_timestamp,
    resample,
)
from traider.screener.engine import (
    SCREENER_HORIZON_DAYS,
    TRADING_MINUTES_PER_DAY,
    ExclusionRecord,
    InstrumentData,
    ScreenerRequest,
    _apply_tradability,
    _serialize_run,
)
from traider.screener.factors import (
    FactorParams,
    assert_factors_causal,
    compute_factors,
)
from traider.screener.scoring import (
    ScoringWeights,
    candidate_weights,
    score_rows,
    select_weights,
)
from traider.screener.strategies import (
    NO_SIGNAL,
    StrategyParams,
    compute_signal,
    prepare_signal_series,
    simulate_from_series,
    simulate_strategy,
)

# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

#: A Monday inside the MOEX main session; 10:00 Europe/Moscow == 07:00 UTC.
SESSION_START = datetime(2024, 5, 6, 7, 0, tzinfo=UTC)


def make_session_bars(
    start: datetime,
    count: int,
    *,
    interval_min: int = 1,
    base_price: float = 100.0,
    drift: float = 0.0,
    volume: float = 10_000.0,
    source_delay: timedelta = DEFAULT_SOURCE_DELAY,
) -> list[dict[str, Any]]:
    """Deterministic 1-minute bars starting at ``start``.

    ``ts`` is the bar's open, ``available_at`` its close plus the source delay —
    exactly what :func:`traider.market.sync.normalise_rows` produces.
    """
    rows: list[dict[str, Any]] = []
    price = base_price
    for index in range(count):
        opened = start + timedelta(minutes=index * interval_min)
        closed = opened + timedelta(minutes=interval_min)
        close = price + drift
        rows.append(
            {
                "ts": opened,
                "available_at": closed + source_delay,
                "open": price,
                "high": max(price, close) + 0.10,
                "low": min(price, close) - 0.10,
                "close": close,
                "volume": volume,
                "value": volume * close,
                "interval_min": interval_min,
                "instrument_id": "test-instrument",
                "revision": 1,
            }
        )
        price = close
    return rows


def frame_of(rows: list[dict[str, Any]]) -> pl.DataFrame:
    """Bars -> a typed frame, matching what ``BarStore.read_bars`` returns."""
    if not rows:
        return pl.DataFrame(
            schema={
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
        )
    return pl.DataFrame(rows).with_columns(
        pl.col("ts").dt.replace_time_zone("UTC"),
        pl.col("available_at").dt.replace_time_zone("UTC"),
    )


@pytest.fixture()
def store(tmp_path: Path) -> BarStore:
    return BarStore(root=tmp_path / "parquet")


# ---------------------------------------------------------------------------
# 1-2. Resampling
# ---------------------------------------------------------------------------


def test_resample_aggregates_ohlcv() -> None:
    """Five 1-minute bars collapse into one 5-minute bar with correct OHLCV."""
    rows = make_session_bars(SESSION_START, 5, base_price=100.0)
    # Force a distinguishable shape: opens 100..104, closes 101..105,
    # highs 102..106, lows 99..103.
    for index, row in enumerate(rows):
        row["open"] = 100.0 + index
        row["high"] = 100.0 + index + 2.0
        row["low"] = 100.0 + index - 1.0
        row["close"] = 100.0 + index + 1.0
        row["volume"] = 10.0
        row["value"] = 1000.0
    result = resample(frame_of(rows), 5, source_interval=1)

    assert result.height == 1
    bar = result.row(0, named=True)
    assert bar["open"] == pytest.approx(100.0)  # first open
    assert bar["close"] == pytest.approx(105.0)  # last close
    assert bar["high"] == pytest.approx(106.0)  # max high
    assert bar["low"] == pytest.approx(99.0)  # min low
    assert bar["volume"] == pytest.approx(50.0)  # summed
    assert bar["value"] == pytest.approx(5000.0)
    assert bar["partial"] is False


def test_resample_never_mixes_sessions() -> None:
    """A bucket must not span the session break: bars are grouped per session.

    MOEX sessions are 06:50-09:49, 10:00-18:39 and 19:00-23:49 MSK. Bars are
    placed just before the main session's close and just after the evening
    session's open, so a naive 15-minute bucket would merge two sessions.
    """
    # 18:00 MSK == 15:00 UTC (end of the main session).
    main_tail = datetime(2024, 5, 6, 15, 0, tzinfo=UTC)
    # 19:00 MSK == 16:00 UTC (start of the evening session).
    evening_head = datetime(2024, 5, 6, 16, 0, tzinfo=UTC)
    rows = make_session_bars(main_tail, 15) + make_session_bars(evening_head, 15)
    result = resample(frame_of(rows), 15, source_interval=1)

    # Two sessions => two buckets. Ignoring the break would yield a single one.
    assert result.height == 2, result.select("ts", "open", "close").to_dicts()
    first, second = result.sort("ts").iter_rows(named=True)
    assert first["ts"] == main_tail
    assert second["ts"] == evening_head
    # Each bucket holds only its own session's bars: open/close both come from
    # that session's first/last bar, so the two must be one hour apart.
    assert second["ts"] - first["ts"] == timedelta(hours=1)
    assert first["close"] == pytest.approx(rows[14]["close"])
    assert second["open"] == pytest.approx(rows[15]["open"])


def test_resample_excludes_partial_buckets_by_default() -> None:
    """A short tail bucket is dropped unless partial bars are requested."""
    rows = make_session_bars(SESSION_START, 7)  # one full 5-min bucket + 2 bars
    default = resample(frame_of(rows), 5, source_interval=1)
    with_partial = resample(frame_of(rows), 5, source_interval=1, include_partial=True)

    assert default.height == 1
    assert default["partial"].to_list() == [False]
    assert with_partial.height == 2
    assert with_partial["partial"].to_list() == [False, True]


def test_resample_available_at_is_not_before_close() -> None:
    """``available_at`` must be at or after the aggregated bar's close."""
    rows = make_session_bars(SESSION_START, 100)
    result = resample(frame_of(rows), 15, source_interval=1)

    assert result.height > 0
    for bar in result.iter_rows(named=True):
        closed = bar["ts"] + timedelta(minutes=15)
        assert bar["available_at"] >= closed, "bar became available before it closed"
        assert bar["available_at"] <= closed + DEFAULT_SOURCE_DELAY + timedelta(seconds=1)


def test_iss_timestamp_is_moscow_wall_clock() -> None:
    """An ISS candle ``begin`` is MSK wall clock, not UTC."""
    moment = parse_iss_timestamp("2024-05-06 10:00:00")
    assert moment == SESSION_START
    assert moment.tzinfo is not None


# ---------------------------------------------------------------------------
# 3. No look-ahead in the screener
# ---------------------------------------------------------------------------


def _breakout_frame(*, price_jump: float, bars: int = 200) -> pl.DataFrame:
    """Flat series followed by one breakout bar used as the signal bar."""
    rows = make_session_bars(SESSION_START, bars, base_price=100.0)
    for index, row in enumerate(rows[:-2]):
        row["open"] = row["close"] = 100.0
        row["high"] = 100.2
        row["low"] = 99.8
        row["volume"] = 50_000.0
        row["value"] = 5_000_000.0
    # The signal bar: a clean upside breakout.
    signal_row = rows[-2]
    signal_row["open"] = 100.0
    signal_row["close"] = 100.0 + price_jump
    signal_row["high"] = 100.0 + price_jump + 5.0
    signal_row["low"] = 99.9
    signal_row["volume"] = 50_000.0
    # The execution bar: its open is what the trade must use.
    exec_row = rows[-1]
    exec_row["open"] = 100.0 + price_jump
    exec_row["close"] = 100.0 + price_jump
    exec_row["high"] = 100.0 + price_jump + 1.0
    exec_row["low"] = 100.0 + price_jump - 1.0
    exec_row["volume"] = 50_000.0
    exec_row["value"] = 5_000_000.0
    return frame_of(rows)


def test_signal_does_not_read_the_signal_bar_extremes() -> None:
    """Changing the signal bar's high/low must not change the generated signal."""
    low_wick = _breakout_frame(price_jump=1.0)
    high_wick = low_wick.with_columns(
        pl.when(pl.int_range(0, pl.len()) == low_wick.height - 2)
        .then(pl.col("high") + 500.0)  # absurd wick on the signal bar only
        .otherwise(pl.col("high"))
        .alias("high")
    )
    params = StrategyParams(commission_bps=0, slippage_bps=0)
    left = compute_signal(low_wick, "breakout", params)["signal"].to_list()
    right = compute_signal(high_wick, "breakout", params)["signal"].to_list()

    assert left == right, "the signal depended on the signal bar's own high"


def test_entry_uses_next_bar_open() -> None:
    """Execution price is the bar after the signal, never the signal bar's close."""
    frame = _breakout_frame(price_jump=1.0)
    params = StrategyParams(
        commission_bps=0,
        slippage_bps=0,
        stop_atr_mult=50.0,  # never hit, so the exit is horizon/end-of-data
        take_atr_mult=50.0,
        min_ready_bars=20,
        lot_size=1,
        capital=1_000_000.0,
    )
    trades = simulate_strategy(
        frame, "breakout", 60, params, interval_min=1, instrument_id="test-instrument"
    )
    assert trades, "the synthetic breakout must produce at least one trade"

    bars = frame.to_dicts()
    for trade in trades:
        entry_moment = _parse(trade.entry_ts)
        signal_moment = _parse(trade.signal_ts)
        assert entry_moment > signal_moment, "entry happened on or before the signal bar"
        entry_row = next(row for row in bars if row["ts"] == entry_moment)
        assert trade.entry_price == pytest.approx(entry_row["open"], rel=1e-9)
        assert trade.entry_price > 0


def test_truncating_future_bars_keeps_past_trades_identical() -> None:
    """A trade must not change when only later bars are removed (causality)."""
    frame = _breakout_frame(price_jump=1.0, bars=240)
    params = StrategyParams(commission_bps=0, slippage_bps=0, min_ready_bars=20)
    full = simulate_strategy(frame, "breakout", 15, params, interval_min=1, instrument_id="x")
    assert full

    # Keep only bars up to the exit of the first trade: that trade must survive.
    cut_moment = _parse(full[0].exit_ts)
    truncated = frame.filter(pl.col("ts") <= cut_moment)
    partial = simulate_strategy(
        truncated, "breakout", 15, params, interval_min=1, instrument_id="x"
    )
    assert partial, "the first trade disappeared when future bars were removed"
    assert partial[0].entry_ts == full[0].entry_ts
    assert partial[0].entry_price == pytest.approx(full[0].entry_price)
    assert partial[0].exit_ts == full[0].exit_ts


def test_factors_are_prefix_causal() -> None:
    """The factor guard accepts a causal frame (a sanity check on the probe itself)."""
    frame = frame_of(make_session_bars(SESSION_START, 240, drift=0.01))
    assert_factors_causal(compute_factors(frame, FactorParams()), probes=3)


def test_no_signal_means_no_trade() -> None:
    """A flat series generates no breakout signal and therefore no trades."""
    rows = make_session_bars(SESSION_START, 200)
    for row in rows:
        row["open"] = row["close"] = 100.0
        row["high"] = 100.1
        row["low"] = 99.9
    frame = frame_of(rows)
    signals = compute_signal(frame, "breakout")["signal"].to_list()
    assert all(value == NO_SIGNAL for value in signals)
    assert simulate_strategy(frame, "breakout", 30, interval_min=1, instrument_id="x") == []


# ---------------------------------------------------------------------------
# 4. Scoring is fitted on train+validation only
# ---------------------------------------------------------------------------


def _scoring_row(instrument_id: str, expectancy: float, drawdown: float) -> dict[str, Any]:
    return {
        "instrument_id": instrument_id,
        "secid": instrument_id.upper(),
        "net_expectancy": expectancy,
        "median_trade_return": expectancy,
        "share_positive_windows": 0.6,
        "win_rate": 0.55,
        "turnover": 1_000_000.0,
        "liquidity": 1_000_000.0,
        "max_drawdown": drawdown,
        "trade_count": 40,
        "uncertainty": 0.01,
    }


def test_select_weights_reports_test_split_unused() -> None:
    """The fitted report must state that the test split was not consulted."""
    train = [_scoring_row(f"i{index}", 0.01 * (index + 1), 0.05) for index in range(5)]
    validation = [_scoring_row(f"v{index}", 0.02 * (index + 1), 0.04) for index in range(5)]

    weights, report = select_weights(
        candidate_weights(), train_rows=train, validation_rows=validation, positions=3
    )

    assert isinstance(weights, ScoringWeights)
    assert report["test_used"] is False
    assert set(report["fitted_on"]) == {"train", "validation"}
    assert report["validation_rows"] == len(validation)
    assert sum(weights.as_dict().values()) == pytest.approx(1.0)


def test_scoring_ranks_better_instruments_higher() -> None:
    """Higher expectancy and lower drawdown must rank first."""
    rows = [
        _scoring_row("good", 0.05, 0.02),
        _scoring_row("mid", 0.01, 0.10),
        _scoring_row("bad", -0.02, 0.30),
    ]
    scored = score_rows(rows)
    order = [item["instrument_id"] for item in scored]

    assert order == ["good", "mid", "bad"]
    assert scored[0]["rank"] == 1
    assert scored[0]["score"] >= scored[-1]["score"]
    assert all(item["selection_reason"] for item in scored)


def test_scoring_is_deterministic_for_identical_rows() -> None:
    """Equal inputs must produce a stable, tie-broken order."""
    rows = [_scoring_row("b", 0.01, 0.05), _scoring_row("a", 0.01, 0.05)]
    first = [item["instrument_id"] for item in score_rows(rows)]
    second = [item["instrument_id"] for item in score_rows(list(reversed(rows)))]

    assert first == second == ["a", "b"]


# ---------------------------------------------------------------------------
# 5. Tradability filter explains itself
# ---------------------------------------------------------------------------


def test_tradability_excludes_illiquid_instrument_with_reason() -> None:
    """A zero-turnover instrument is excluded with an explicit Russian reason."""
    liquid = frame_of(make_session_bars(SESSION_START, 200, volume=10_000.0))
    illiquid = liquid.with_columns(pl.lit(0.0).alias("value"))

    datasets = [
        InstrumentData("liquid", "LIQ", "Ликвидный", "T", 1, liquid),
        InstrumentData("illiquid", "ILLIQ", "Неликвид", "T", 1, illiquid),
    ]
    request = ScreenerRequest(min_observations=120)
    tradable, excluded = _apply_tradability(
        datasets, request=request, as_of=SESSION_START + timedelta(hours=4)
    )

    assert [item.instrument_id for item in tradable] == ["liquid"]
    assert len(excluded) == 1
    record = excluded[0]
    assert isinstance(record, ExclusionRecord)
    assert record.instrument_id == "illiquid"
    assert "неликвиден" in record.reason.lower()
    assert record.as_dict()["detail"]["mean_turnover"] == 0.0


def test_tradability_excludes_short_history_and_bad_status() -> None:
    """Too few bars and a non-tradable status are both reported, not dropped."""
    short = frame_of(make_session_bars(SESSION_START, 10, volume=10_000.0))
    good = frame_of(make_session_bars(SESSION_START, 200, volume=10_000.0))

    datasets = [
        InstrumentData("short", "SHORT", "Короткая история", "T", 1, short),
        InstrumentData("halted", "HALT", "Приостановлен", "N", 1, good),
        InstrumentData("ok", "OK", "Нормальный", "T", 1, good),
    ]
    request = ScreenerRequest(min_observations=120)
    tradable, excluded = _apply_tradability(
        datasets, request=request, as_of=SESSION_START + timedelta(hours=4)
    )

    assert [item.instrument_id for item in tradable] == ["ok"]
    reasons = {item.instrument_id: item.reason for item in excluded}
    assert "наблюдений" in reasons["short"]
    assert "статус" in reasons["halted"].lower()
    assert len(tradable) + len(excluded) == len(datasets)


def test_screener_universe_defaults_to_history_and_accepts_all() -> None:
    """A whole-market scan is an explicit opt-in, never the silent default."""
    assert ScreenerRequest.parse({}).universe == "history"
    assert ScreenerRequest.parse({"universe": "all"}).universe == "all"
    with pytest.raises(Exception):
        ScreenerRequest.parse({"universe": "everything"})


# ---------------------------------------------------------------------------
# 6. Auto-refresh is inert on an empty database
# ---------------------------------------------------------------------------


def test_screener_default_moment_is_the_newest_stored_bar(databases: Any) -> None:
    """A historical run defaults to the last stored bar, not to the wall clock.

    Using ``now()`` made an idle dataset older than ``max_staleness_minutes``
    look stale and produced an empty run even though the history was valid.
    """
    latest = datetime(2026, 12, 15, 17, 50, tzinfo=UTC)
    databases.market.execute(
        "INSERT INTO bar_coverage(instrument_id, interval_min, day, bar_count,"
        " first_ts, last_ts, revision, source, available_at, status, checksum, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "inst_test",
            1,
            "2026-12-15",
            10,
            "2026-12-15T17:40:00Z",
            "2026-12-15T17:49:00Z",
            1,
            "moex-iss",
            latest.isoformat().replace("+00:00", "Z"),
            "partial",
            "x",
            latest.isoformat().replace("+00:00", "Z"),
        ),
    )
    request = ScreenerRequest.parse({"interval_min": 60, "horizon_min": 60})
    assert request.as_of_iso == "2026-12-15T17:50:00Z"


def test_auto_refresh_is_inert_on_empty_database(databases: Any) -> None:
    """With no catalog and no bars the scheduler asks for discovery, not sync."""
    now = SESSION_START + timedelta(hours=2)

    assert should_refresh_market(market_db=databases.market, now=now) is True
    assert pending_bar_sync(market_db=databases.market, now=now) is None


def test_pending_bar_sync_skips_weekend(databases: Any) -> None:
    """On a Saturday the newest uncovered session is a weekday, never the weekend."""
    _seed_instrument(databases.market, "SBER-TQBR")
    saturday = datetime(2024, 5, 11, 12, 0, tzinfo=UTC)
    request = pending_bar_sync(market_db=databases.market, now=saturday)

    assert request is not None, "a weekday session is still uncovered"
    session_day = datetime.fromisoformat(str(request["end_day"])).date()
    assert session_day.weekday() < 5, f"sync target landed on a weekend: {session_day}"
    assert request["interval_min"] >= 1
    assert request["instrument_ids"] == ["SBER-TQBR"]
    assert request["source_interval_min"] == 1


def test_pending_bar_sync_is_silent_while_the_session_runs(databases: Any) -> None:
    """During a live session no sync is requested: the day is not final yet."""
    _seed_instrument(databases.market, "SBER-TQBR")
    mid_session = datetime(2024, 5, 6, 12, 0, tzinfo=UTC)  # 15:00 MSK, main session

    assert pending_bar_sync(market_db=databases.market, now=mid_session) is None


def test_pending_bar_sync_is_silent_once_coverage_is_settled(databases: Any) -> None:
    """A day already stored as ``complete`` must not be downloaded again."""
    _seed_instrument(databases.market, "SBER-TQBR")
    saturday = datetime(2024, 5, 11, 12, 0, tzinfo=UTC)
    first = pending_bar_sync(market_db=databases.market, now=saturday)
    assert first is not None

    target_day = str(first["end_day"])
    databases.market.execute(
        "INSERT INTO bar_coverage(instrument_id, interval_min, day, bar_count, status, updated_at)"
        " VALUES(?,?,?,?,?,?)",
        ("SBER-TQBR", 5, target_day, 100, "complete", "2024-05-11T00:00:00Z"),
    )

    later = pending_bar_sync(market_db=databases.market, now=saturday)
    assert later is None or str(later["end_day"]) < target_day


def test_should_refresh_market_respects_catalog_age(databases: Any) -> None:
    """A freshly updated catalog does not trigger another discovery run."""
    now = datetime(2024, 5, 6, 12, 0, tzinfo=UTC)
    _seed_instrument(databases.market, "SBER-TQBR")
    databases.market.execute(
        "INSERT INTO discovery_state(key, value, updated_at) VALUES(?,?,?)",
        ("catalog", "{}", now.isoformat().replace("+00:00", "Z")),
    )

    assert should_refresh_market(market_db=databases.market, now=now) is False
    stale = now + timedelta(hours=7)
    assert should_refresh_market(market_db=databases.market, now=stale) is True


# ---------------------------------------------------------------------------
# BarStore integration
# ---------------------------------------------------------------------------


def test_bar_store_roundtrip_seconds_the_cutoff(store: BarStore) -> None:
    """Written bars are readable and a cutoff hides bars available later."""
    rows = make_session_bars(SESSION_START, 30)
    store.write_bars("test-instrument", 1, rows, revision=1)

    everything = store.read_bars("test-instrument", 1)
    assert everything.height == 30

    # Cut between bar 10 and 11: only bars whose available_at <= cutoff remain.
    cutoff_moment = rows[9]["available_at"]
    visible = store.read_bars(
        "test-instrument", 1, cutoff=cutoff_moment.isoformat().replace("+00:00", "Z")
    )
    assert visible.height == 10
    assert visible.get_column("available_at").max() <= cutoff_moment


def test_ephemeral_dir_is_isolated(store: BarStore, tmp_path: Path) -> None:
    """The store writes under the injected root, not the global parquet root."""
    store.write_bars("iso", 1, make_session_bars(SESSION_START, 5))
    assert (tmp_path / "parquet" / "bars").exists()
    assert store.read_bars("iso", 1).height == 5


# ---------------------------------------------------------------------------
# Utils
# ---------------------------------------------------------------------------


def _parse(value: str) -> datetime:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _seed_instrument(db: Any, instrument_id: str, *, status: str = "T") -> None:
    """Insert one tradable catalog row (the minimum auto-refresh needs)."""
    db.execute(
        "INSERT INTO instruments(instrument_id, secid, board, short_name, trading_status,"
        " discovered_at, updated_at) VALUES(?,?,?,?,?,?,?)",
        (
            instrument_id,
            instrument_id.split("-")[0],
            "TQBR",
            instrument_id,
            status,
            "2024-05-06T07:00:00Z",
            "2024-05-06T07:00:00Z",
        ),
    )


def _msk_hour(moment: datetime) -> int:
    """Moscow wall-clock hour, used only to classify a bar's session."""
    return int((moment + timedelta(hours=3)).hour)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail loudly if a test ever reaches for the network."""

    def _blocked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("tests must not perform network I/O")

    monkeypatch.setattr("httpx.Client.get", _blocked)
    yield


def test_factors_do_not_reference_the_future() -> None:
    """``range_high_prev`` must be shifted: it cannot include the current bar."""
    frame = frame_of(make_session_bars(SESSION_START, 60, drift=0.5))
    enriched = compute_factors(frame, FactorParams())
    rows = enriched.to_dicts()

    # A window high that included the current bar would equal that bar's high.
    for index, row in enumerate(rows):
        if index == 0 or not _is_finite(row.get("range_high_prev")):
            continue
        highs_so_far = max(item["high"] for item in rows[:index])
        assert row["range_high_prev"] == pytest.approx(highs_so_far, rel=1e-9), (
            "range_high_prev included the current bar"
        )


def _is_finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and math.isfinite(float(value))


def test_screener_costs_come_from_the_fee_profile_not_the_preset(databases: Any) -> None:
    """A preset must not invent its own tariff."""
    from traider.research import fees as FEES
    from traider.screener.strategies import strategy_params_for_preset

    profile = FEES.profile_from_payload({"buy_bps": "0", "sell_bps": "3"})
    for preset in ("balanced", "volatile", "liquid"):
        params = strategy_params_for_preset(preset, fee_profile=profile)
        assert params.fee_profile_id == profile.profile_id
        assert params.fee_profile_status == "assumption"
        assert params.commission_sell_bps == 3.0
        assert params.commission_buy_bps == 0.0
        # 0 % buy + 2 bps slippage in, 3 bps sell + 2 bps slippage out.
        assert params.round_trip_cost_bps == pytest.approx(7.0), preset


def test_two_presets_with_one_profile_charge_the_same_round_trip(databases: Any) -> None:
    """The same fee scenario must give the same cost regardless of the preset."""
    from traider.screener.strategies import strategy_params_for_preset

    balanced = strategy_params_for_preset("balanced")
    volatile = strategy_params_for_preset("volatile")
    assert balanced.round_trip_cost_bps == volatile.round_trip_cost_bps
    assert balanced.fee_profile_id == volatile.fee_profile_id


def test_a_confirmed_tariff_is_reported_as_confirmed(databases: Any) -> None:
    from traider.research import fees as FEES
    from traider.screener.strategies import strategy_params_for_preset

    profile = FEES.profile_from_spec(
        {"buy_bps": "0", "sell_bps": "3", "status": "confirmed", "profile_id": "tariff"}
    )
    params = strategy_params_for_preset("balanced", fee_profile=profile)
    assert params.fee_profile_status == "confirmed"
    assert params.round_trip_cost_bps == pytest.approx(0 + 2 + 3 + 2)


def test_screener_drawdown_counts_an_opening_loss() -> None:
    """The curve must start at the capital from *before* the first trade."""
    from traider.screener.engine import _max_drawdown

    assert _max_drawdown([1.0, 0.95, 1.10, 0.99]) == pytest.approx(0.10)
    # A curve that starts at the post-trade value (the old call shape) reports 0;
    # the metrics builder always prepends the initial capital.
    assert _max_drawdown([0.95, 0.96]) == pytest.approx(0.0)


def test_a_single_observation_has_unknown_uncertainty() -> None:
    """One trade is not maximum certainty: uncertainty is 'unknown', not 0."""
    from traider.screener.engine import _metrics
    from traider.screener.strategies import Trade

    trade = Trade(
        instrument_id="inst_a",
        strategy="breakout",
        side="long",
        signal_ts="2024-06-03T07:00:00Z",
        entry_ts="2024-06-03T07:15:00Z",
        exit_ts="2024-06-03T07:30:00Z",
        entry_price=100.0,
        exit_price=101.0,
        stop_price=99.0,
        take_price=102.0,
        quantity=10,
        bars_held=1,
        gross_return=0.01,
        net_return=0.005,
        exit_reason="take",
        participation=0.1,
        notional=1000.0,
    )
    single = _metrics([trade])
    assert single["uncertainty"] is None, "a single observation has no error estimate"
    assert _metrics([])["uncertainty"] is None
    two = _metrics([trade, trade])
    assert two["uncertainty"] == 0.0, "identical trades have zero measured spread"


def test_liquidity_component_uses_market_turnover() -> None:
    """The liquidity score must not be the strategy's own traded notional."""
    from traider.screener.scoring import ScoringParams, component_value

    row = {"market_turnover": 5_000_000.0, "turnover": 12.0, "liquidity": 1.0}
    assert component_value(row, "liquidity", ScoringParams()) == 5_000_000.0


def test_screener_metrics_include_the_initial_capital_in_the_curve() -> None:
    """The first trade's loss must count as drawdown, not be measured from itself."""
    from traider.screener.engine import _metrics
    from traider.screener.strategies import Trade

    def _trade(net: float) -> Trade:
        return Trade(
            instrument_id="inst_a",
            strategy="breakout",
            side="long",
            signal_ts="2024-06-03T07:00:00Z",
            entry_ts="2024-06-03T07:15:00Z",
            exit_ts="2024-06-03T07:30:00Z",
            entry_price=100.0,
            exit_price=100.0,
            stop_price=99.0,
            take_price=102.0,
            quantity=10,
            bars_held=1,
            gross_return=0.0,
            net_return=net,
            exit_reason="time",
            participation=0.1,
            notional=1000.0,
        )

    losing_first = _metrics([_trade(-0.05), _trade(0.01)])
    assert losing_first["max_drawdown"] == pytest.approx(0.05), (
        "a loss on the opening trade is a drawdown from the initial capital"
    )


def test_screener_splits_span_the_whole_evaluated_set(databases: Any) -> None:
    """Windows must not be taken from whichever instrument sorts first."""
    from datetime import UTC, datetime, timedelta

    from traider.screener.engine import InstrumentData, _market_splits

    base = datetime(2024, 6, 3, 7, 0, tzinfo=UTC)

    def _bars(start_offset_hours: int, bars: int):
        return pl.DataFrame(
            {
                "ts": [base + timedelta(hours=start_offset_hours, minutes=15 * i) for i in range(bars)],
                "open": [100.0] * bars,
                "high": [101.0] * bars,
                "low": [99.0] * bars,
                "close": [100.5] * bars,
                "volume": [1000.0] * bars,
                "value": [100_000.0] * bars,
            }
        )

    # The alphabetically first name has a short, late history; another spans the month.
    short = InstrumentData("inst_a", "AAA", "A", "T", 1, _bars(start_offset_hours=24 * 25, bars=40))
    long_one = InstrumentData("inst_b", "BBB", "B", "T", 1, _bars(start_offset_hours=0, bars=400))
    splits = _market_splits([short, long_one])
    assert splits["train_start"] == base.isoformat().replace("+00:00", "Z"), (
        "the window must start with the earliest bar of the whole set"
    )
    assert splits["test_start"] == splits["validation_end"], "windows are contiguous"
    assert splits["train_end"] == splits["validation_start"]
    assert splits["validation_start"] > splits["train_start"]

    only_short = _market_splits([short])
    assert only_short["train_start"] != splits["train_start"], (
        "a shorter set must produce its own boundaries, not inherit another's"
    )


def test_screener_auto_prepare_matches_the_helper_signature(databases: Any, tmp_path: Path) -> None:
    """Regression for the historical ``market_db`` TypeError in auto-prepare.

    The run log showed ``_prepare_missing_history() got an unexpected keyword
    argument 'market_db'``: the caller and the helper disagreed about the
    signature, so auto-preparation could never work. This pins the call shape
    without any network access (``ctx=None`` returns early, before a fetch).
    """
    from traider.screener.engine import _prepare_missing_history

    store = BarStore(tmp_path / "parquet")
    request = ScreenerRequest(interval_min=5, min_observations=10)
    start = datetime(2024, 6, 3, 7, 0, tzinfo=UTC)
    prepared = _prepare_missing_history(
        None,
        request=request,
        instruments=[{"instrument_id": "inst_a", "secid": "AAA"}],
        market_db=databases.market,
        store=store,
        history_start=start,
        history_end=start + timedelta(days=5),
    )
    assert prepared == 0, "no job context means no download, not a crash"


def test_auto_prepare_is_bounded_and_trusts_an_explicit_list(
    databases: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole-market run downloads a bounded slice; an explicit list is honoured.

    The plan requires that the screener prepares its own history but never turns
    one click into an unbounded download. ``_prepare_missing_history`` is called
    with a stand-in sync that records what it was asked for.
    """
    from traider.screener import engine as E

    store = BarStore(Path(engine_store_root(monkeypatch)))
    calls: list[dict[str, Any]] = []

    def _fake_sync(ctx: Any, parsed: Any) -> dict[str, Any]:
        calls.append({"ids": list(parsed.instrument_ids or [])})
        return {"instruments_synced": len(parsed.instrument_ids or [])}

    monkeypatch.setattr(E, "_instruments_without_bars", lambda *a, **k: list(a[2]))
    monkeypatch.setattr("traider.market.sync.sync_history", _fake_sync)
    monkeypatch.setattr(
        "traider.market.sync.ensure_interval_history", lambda **kwargs: []
    )

    class _Ctx:
        def progress(self, *args: Any, **kwargs: Any) -> None:
            return None

    instruments = [
        {"instrument_id": f"inst_{index:03d}", "secid": f"S{index}"}
        for index in range(E.AUTO_PREPARE_UNIVERSE_LIMIT + 7)
    ]
    start = datetime(2024, 6, 3, 7, 0, tzinfo=UTC)
    end = start + timedelta(days=5)
    prepared = E._prepare_missing_history(
        _Ctx(),
        request=ScreenerRequest(interval_min=5, min_observations=10),
        instruments=instruments,
        market_db=databases.market,
        store=store,
        history_start=start,
        history_end=end,
    )
    assert prepared == E.AUTO_PREPARE_UNIVERSE_LIMIT
    assert len(calls[0]["ids"]) == E.AUTO_PREPARE_UNIVERSE_LIMIT, "bounded, not unbounded"

    calls.clear()
    explicit = [instruments[3]["instrument_id"]]
    E._prepare_missing_history(
        _Ctx(),
        request=ScreenerRequest(
            interval_min=5, min_observations=10, instrument_ids=explicit
        ),
        instruments=[instruments[3]],
        market_db=databases.market,
        store=store,
        history_start=start,
        history_end=end,
    )
    assert calls[0]["ids"] == explicit, "an explicit universe is trusted as-is"


def engine_store_root(monkeypatch: pytest.MonkeyPatch) -> str:
    from traider.config import get_settings

    return str(get_settings().parquet_root)


def test_screener_horizon_is_configured_in_trading_days() -> None:
    """Horizon options are trading days; minutes are derived internally."""
    assert TRADING_MINUTES_PER_DAY == 520
    assert SCREENER_HORIZON_DAYS == (1, 3, 5, 10, 20, 30)

    parsed = ScreenerRequest.parse({"horizon_days": 5, "horizons_days": [5]})
    assert parsed.horizon_days == 5
    assert parsed.horizon_min == 5 * TRADING_MINUTES_PER_DAY
    assert parsed.horizons == (5 * TRADING_MINUTES_PER_DAY,)

    # A single selected day is evaluated, not the whole 7-horizon grid.
    single = ScreenerRequest.parse({"horizon_days": 3, "horizons_days": [3]})
    assert single.horizons == (3 * TRADING_MINUTES_PER_DAY,)

    # Legacy callers that still send minutes keep working without a day label.
    legacy = ScreenerRequest.parse({"horizon_min": 60})
    assert legacy.horizon_days is None
    assert 60 in legacy.horizons


def test_screener_rejects_unsupported_horizon_days() -> None:
    with pytest.raises(Exception):
        ScreenerRequest.parse({"horizon_days": 7, "horizons_days": [7]})
    with pytest.raises(Exception):
        ScreenerRequest.parse({"horizons_days": "5"})


def test_presimulated_signal_series_matches_simulate_strategy() -> None:
    """Preparing a signal series once per strategy must not change trades."""
    frame = frame_of(make_session_bars(SESSION_START, 180, drift=0.05))
    params = StrategyParams(min_ready_bars=25)
    direct = simulate_strategy(
        frame, "breakout", 30, params, interval_min=1, instrument_id="x"
    )

    enriched = compute_signal(frame, "breakout", params)
    series = prepare_signal_series(enriched)
    reused = [
        simulate_from_series(series, "breakout", horizon, params, interval_min=1, instrument_id="x")
        for horizon in (30, 60)
    ]
    assert reused[0] == direct


def test_light_run_list_strips_heavy_fields() -> None:
    row = {
        "params": "{\"horizon_days\": 5}",
        "results": (
            "[{\"instrument_id\": \"i1\", \"secid\": \"SBER\", \"score\": 1.0,"
            " \"train\": {\"windows\": [1, 2], \"trade_count\": 3},"
            " \"validation\": {\"windows\": [1]}, \"test\": {\"windows\": [1]}}]"
        ),
        "excluded": "[{\"reason\": \"x\"}]",
        "summary": "{\"survivorship_bias_reason\": \"r\"}",
        "positions": 1,
    }
    light = _serialize_run(row, light=True)
    assert light["excluded"] == []
    assert "train" not in light["results"][0]
    assert light["results"][0]["secid"] == "SBER"
    assert light["selected"] == light["results"]

    full = _serialize_run(row)
    assert "windows" not in full["results"][0]["train"]
    assert full["results"][0]["train"]["trade_count"] == 3
