"""Тесты индикаторов, аллокатора и внутридневной сетки горизонтов.

Проверяется то, что легко сломать незаметно:

* причинность индикаторов (усечение будущего не меняет прошлое);
* отсутствие NaN/inf в готовых значениях и явные ``null`` в прогреве;
* соблюдение лимитов аллокатора (концентрация, минимальный размер сделки,
  ликвидность бара);
* запрет переноса внутридневной позиции через ночь;
* разбор горизонтов 15…360 минут и отказ за пределами диапазона.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import polars as pl
import pytest

from traider import indicators as I
from traider.research import allocator as A
from traider.screener.engine import (
    MAX_INTRADAY_HORIZON_MIN,
    MIN_INTRADAY_HORIZON_MIN,
    ScreenerRequest,
)
from traider.screener.factors import FactorParams, compute_factors
from traider.screener.strategies import StrategyParams, simulate_strategy


def _bars(count: int = 240, *, minutes: int = 5, sessions: int = 6) -> pl.DataFrame:
    """Детерминированные бары с сессиями по ``count // sessions`` штук."""
    per_session = max(1, count // sessions)
    timestamps: list[datetime] = []
    for day in range(sessions):
        base = datetime(2026, 3, 2, 7, 0) + timedelta(days=day)
        for index in range(per_session):
            timestamps.append(base + timedelta(minutes=minutes * index))
    prices: list[float] = []
    price = 100.0
    for index in range(len(timestamps)):
        # Детерминированная волна без случайности: тест не должен «мигать».
        drift = 0.0015 * (1 if index % 7 < 4 else -1)
        price = max(1.0, price * (1.0 + drift))
        prices.append(price)
    volumes = [100_000.0 * (1.0 + (index % 5) * 0.2) for index in range(len(timestamps))]
    return pl.DataFrame(
        {
            "ts": timestamps,
            "open": prices,
            "high": [value * 1.002 for value in prices],
            "low": [value * 0.998 for value in prices],
            "close": prices,
            "volume": volumes,
            "value": [price * volume for price, volume in zip(prices, volumes)],
        }
    )


# ---------------------------------------------------------------------------
# Индикаторы
# ---------------------------------------------------------------------------


def test_indicator_catalog_is_complete_and_unique() -> None:
    ids = [spec.indicator_id for spec in I.INDICATOR_CATALOG]
    assert len(ids) == len(set(ids))
    assert len(ids) >= 35, "набор индикаторов должен быть заметно шире прежних 6"
    payload = I.catalog_payload()
    assert payload["total"] == len(ids)
    assert {group["group"] for group in payload["groups"]} == set(I.INDICATOR_GROUPS)


def test_every_indicator_produces_finite_values_after_warmup() -> None:
    frame = _bars()
    out = I.compute_indicators(frame, I.INDICATOR_IDS)
    warmup = I.warmup_of(I.INDICATOR_IDS)
    assert warmup > 0
    tail = out.tail(len(out) - warmup - 5)
    for indicator_id in I.INDICATOR_IDS:
        values = [value for value in tail[indicator_id].to_list() if value is not None]
        assert values, f"{indicator_id}: нет значений после прогрева"
        assert all(abs(value) < 1e6 for value in values), f"{indicator_id}: подозрительно большое значение"
        assert all(value == value for value in values), f"{indicator_id}: NaN"


def test_indicators_are_causal_under_truncation() -> None:
    """Усечение будущего не должно менять прошлые значения индикаторов."""
    frame = _bars(count=200, sessions=5)
    full = I.compute_indicators(frame, I.INDICATOR_IDS)
    cut = 150
    prefix = I.compute_indicators(frame.head(cut), I.INDICATOR_IDS)
    for indicator_id in I.INDICATOR_IDS:
        left = full[indicator_id].head(cut).to_list()
        right = prefix[indicator_id].to_list()
        for position, (a, b) in enumerate(zip(left, right, strict=True)):
            if a is None and b is None:
                continue
            assert a is not None and b is not None, (
                f"{indicator_id}: строка {position} стала null после усечения"
            )
            assert abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b)), (
                f"{indicator_id}: значение {position} изменилось при усечении"
            )


def test_vwap_resets_every_session() -> None:
    frame = _bars(count=120, minutes=5, sessions=4)
    out = I.compute_indicators(frame, ["vwap_dev"])
    # Первый бар каждой сессии: VWAP равна цене этого бара, отклонение ~0.
    sessions = frame["ts"].dt.convert_time_zone("Europe/Moscow").dt.date()
    first_rows = frame.with_columns(sessions.alias("day")).group_by("day").agg(
        pl.col("ts").min().alias("first_ts")
    )
    lookup = {row["day"]: row["first_ts"] for row in first_rows.iter_rows(named=True)}
    merged = out.with_columns(frame["ts"].alias("bar_ts"))
    for row in merged.iter_rows(named=True):
        day = row["bar_ts"].date()
        if lookup.get(day) == row["bar_ts"]:
            assert row["vwap_dev"] == pytest.approx(0.0, abs=1e-9)


def test_donchian_uses_previous_bars_only() -> None:
    """Канал не должен включать текущий бар: иначе пробой «виден» заранее."""
    flat = _bars(count=80, sessions=2)
    # Резкий шип: если текущий бар входит в окно, позиция в канале будет 1.0
    # уже в момент шипа, а не после него.
    values = flat["high"].to_list()
    values[70] = values[70] * 1.5
    frame = flat.with_columns(pl.Series("high", values))
    out = I.compute_indicators(frame, ["donchian_pos_20", "dist_high_20"])
    position = out["donchian_pos_20"][70]
    assert position is not None and position <= 1.0
    # Шип становится максимумом окна только на 71-м баре, значит 71-й бар
    # (закрытие равно обычной цене) не должен показывать «на максимуме».
    later = out["dist_high_20"][71]
    assert later is None or later < 0.0


# ---------------------------------------------------------------------------
# Факторы скринера
# ---------------------------------------------------------------------------


def test_factor_frame_contains_indicators_and_stays_backward_compatible() -> None:
    frame = _bars(count=200, sessions=5)
    enriched = compute_factors(frame, FactorParams())
    assert "rsi_14" in enriched.columns
    assert "macd_hist_pct" in enriched.columns
    assert "range_high_prev" in enriched.columns
    base_only = compute_factors(frame, FactorParams(include_indicators=False))
    assert "rsi_14" not in base_only.columns
    assert "range_high_prev" in base_only.columns


# ---------------------------------------------------------------------------
# Внутридневные горизонты
# ---------------------------------------------------------------------------


def test_intraday_horizon_grid_is_15_to_360_minutes() -> None:
    request = ScreenerRequest.parse({"mode": "intraday", "interval_min": 15})
    assert request.mode == "intraday"
    assert min(request.horizons) >= MIN_INTRADAY_HORIZON_MIN
    assert max(request.horizons) <= MAX_INTRADAY_HORIZON_MIN
    assert request.horizon_days is None


def test_intraday_horizons_reject_out_of_range_values() -> None:
    with pytest.raises(Exception) as excinfo:
        ScreenerRequest.parse({"mode": "intraday", "horizons_min": [5]})
    assert "out of range" in str(excinfo.value)
    with pytest.raises(Exception):
        ScreenerRequest.parse({"mode": "intraday", "horizons_min": [400]})


def test_daily_mode_still_parses_days() -> None:
    request = ScreenerRequest.parse({"horizon_days": 5})
    assert request.mode == "daily"
    assert request.horizon_days == 5
    assert request.horizons == (5 * 520,)


def test_no_intraday_position_crosses_the_night() -> None:
    frame = _bars(count=400, minutes=5, sessions=10)
    params = StrategyParams(force_session_close=True, min_ready_bars=25)
    trades = simulate_strategy(
        frame, "momentum", 360, params, interval_min=5, instrument_id="TEST"
    )
    assert trades, "на тестовых барах должны быть сделки"
    crossing = [
        trade
        for trade in trades
        if trade.entry_ts[:10] != trade.exit_ts[:10]
    ]
    assert not crossing, "внутридневная сделка не должна переноситься через ночь"
    assert all(reason in {"stop", "take", "time", "session_close", "end_of_data"}
               for reason in (trade.exit_reason for trade in trades))


def test_force_session_close_changes_behaviour(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без флага часть сделок действительно ночует — значит флаг не декоративный."""
    frame = _bars(count=400, minutes=5, sessions=10)
    loose = StrategyParams(force_session_close=False, min_ready_bars=25)
    trades = simulate_strategy(
        frame, "momentum", 360, loose, interval_min=5, instrument_id="TEST"
    )
    crossing = [t for t in trades if t.entry_ts[:10] != t.exit_ts[:10]]
    assert crossing, "тест не различает режимы: подберите бары"
    _ = monkeypatch


# ---------------------------------------------------------------------------
# Аллокатор
# ---------------------------------------------------------------------------


def test_allocator_concentrates_only_with_full_confirmation() -> None:
    confirmed = A.Candidate(
        "SBER", score=2.0, atr_pct=0.01, price=300.0, rel_volume=2.0,
        bar_volume=10_000_000.0, edge_lower_bps=9.0,
    )
    others = [
        A.Candidate("GAZP", score=0.4, atr_pct=0.02, price=150.0, rel_volume=1.0,
                    bar_volume=8_000_000.0, edge_lower_bps=1.0),
    ]
    decision = A.allocate([confirmed, *others], capital=1_000_000)
    assert decision.mode == "concentrated"
    assert decision.weights == {"SBER": pytest.approx(0.95, abs=1e-6)}


def test_allocator_refuses_concentration_without_edge_bound() -> None:
    unproven = A.Candidate(
        "SBER", score=2.0, atr_pct=0.01, price=300.0, rel_volume=2.0,
        bar_volume=10_000_000.0, edge_lower_bps=None,
    )
    decision = A.allocate([unproven], capital=1_000_000)
    assert decision.mode == "diversified"
    assert "не подтверждена" in decision.reason


def test_allocator_refuses_concentration_without_volume() -> None:
    quiet = A.Candidate(
        "SBER", score=2.0, atr_pct=0.01, price=300.0, rel_volume=0.4,
        bar_volume=10_000_000.0, edge_lower_bps=9.0,
    )
    decision = A.allocate([quiet], capital=1_000_000)
    assert decision.mode == "diversified"


def test_allocator_caps_by_bar_liquidity() -> None:
    """Даже идеальный сигнал не открывается больше, чем позволяет объём бара."""
    thin = A.Candidate(
        "SMLT", score=3.0, atr_pct=0.02, price=100.0, rel_volume=5.0,
        bar_volume=1_000.0, edge_lower_bps=50.0,
    )
    decision = A.allocate([thin], capital=10_000_000, params=A.AllocatorParams(
        max_participation=0.01,
    ))
    # 1000 акций × 1% × 100 ₽ = 1000 ₽ → 0.01% капитала в 10 млн.
    assert decision.weights["SMLT"] <= 0.0002
    assert decision.mode == "concentrated"


def test_allocator_drops_trades_below_minimum_notional() -> None:
    """Идея, чей вес даёт меньше порога в рублях, не исполняется."""
    tiny = A.Candidate(
        "TINY", score=1.0, atr_pct=0.05, price=10.0, rel_volume=1.0,
        bar_volume=1_000_000.0, edge_lower_bps=2.0,
    )
    params = A.AllocatorParams(min_trade_notional=500_000.0, max_single_weight=0.25)
    decision = A.allocate([tiny], capital=1_000_000, params=params)
    # 25% капитала в одной идее = 250 000 ₽ < 500 000 ₽ порога.
    assert decision.mode == "flat"
    assert decision.weights == {}


def test_allocator_keeps_cash_buffer_and_gross_cap() -> None:
    candidates = [
        A.Candidate(f"T{index}", score=1.0 - index * 0.01, atr_pct=0.01 + index * 0.001,
                    price=100.0, rel_volume=1.0, bar_volume=5_000_000.0)
        for index in range(6)
    ]
    decision = A.allocate(candidates, capital=1_000_000, params=A.AllocatorParams(
        gross_cap=0.9, max_single_weight=0.25, cash_buffer=0.05,
    ))
    assert decision.mode == "diversified"
    assert sum(decision.weights.values()) <= 0.9 + 1e-6
    assert decision.cash_weight >= 0.05 - 1e-6


def test_allocator_ignores_negative_scores_when_short_disabled() -> None:
    pessimistic = A.Candidate(
        "BAD", score=-1.0, atr_pct=0.01, price=100.0, bar_volume=5_000_000.0,
    )
    decision = A.allocate([pessimistic], capital=1_000_000)
    assert decision.weights == {}
    assert decision.mode == "flat"


def test_project_weights_enforces_profile_limits() -> None:
    projected = A.project_weights({"A": 1.0, "B": 0.5}, gross_cap=0.8, max_single_weight=0.4)
    assert projected["A"] == pytest.approx(0.4)
    assert sum(projected.values()) <= 0.8 + 1e-9


def test_turnover_counts_both_sides() -> None:
    assert A.turnover_of({"A": 0.5}, {"B": 0.5}) == pytest.approx(1.0)
    assert A.turnover_of({"A": 0.5}, {"A": 0.5}) == pytest.approx(0.0)
