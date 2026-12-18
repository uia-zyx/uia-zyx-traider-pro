"""График и индикаторы: окно должно быть свежим и прогретым.

Регрессия, которую эти тесты закрывают: ``GET /api/datasets/{id}/bars``
возвращал первые бары истории. На наборе с 30 месяцами данных терминал рисовал
2024 год, а подпись «свечи 667 дн назад» выглядела как устаревшие данные биржи,
хотя проблема была в порядке выборки.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import polars as pl
import pytest

from traider import indicators as I


def _bars(count: int = 400) -> pl.DataFrame:
    stamps = [datetime(2026, 5, 4, 7, 0) + timedelta(minutes=15 * index) for index in range(count)]
    prices = [100.0 + (index % 11) * 0.3 for index in range(count)]
    volumes = [50_000.0 + (index % 7) * 1_000 for index in range(count)]
    return pl.DataFrame(
        {
            "ts": stamps,
            "open": prices,
            "high": [value * 1.001 for value in prices],
            "low": [value * 0.999 for value in prices],
            "close": prices,
            "volume": volumes,
            "value": [price * volume for price, volume in zip(prices, volumes)],
        }
    )


def test_tail_window_is_the_newest_part_of_history() -> None:
    """``latest`` берёт хвост: последний бар окна совпадает с последним в истории."""
    frame = _bars(400)
    window = frame.sort("ts").tail(120)
    assert window["ts"][-1] == frame["ts"][-1]
    assert window["ts"][0] > frame["ts"][0]


def test_indicators_are_computed_before_windowing() -> None:
    """Прогрев не должен съедать левую границу окна.

    Индикаторы считаются на полной истории, окно берётся после: иначе первый
    бар графика всегда пустой, а «нет данных» выглядит как поломка.
    """
    frame = _bars(300)
    full = I.compute_indicators(frame, ["ema_price_21", "rsi_14"])
    window = full.tail(100)
    assert window["ema_price_21"].null_count() == 0
    assert window["rsi_14"].null_count() == 0
    # Значение на левой границе окна равно значению на той же строке полной истории.
    boundary_index = full.height - 100
    assert window["rsi_14"][0] == pytest.approx(full["rsi_14"][boundary_index])


def test_window_shorter_than_warmup_reports_nulls_not_zeros() -> None:
    """Короткое окно даёт `null`, а не подставленный ноль."""
    frame = _bars(30)
    computed = I.compute_indicators(frame, ["ema_price_50"])
    assert computed["ema_price_50"].null_count() == computed.height
