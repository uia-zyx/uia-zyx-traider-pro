"""Causal factor computation over OHLCV bars.

Design rule
-----------
A factor value stored on the row of bar ``t`` may use bars ``0..t`` and nothing
else. Because execution always happens on the *next* bar (see
:mod:`traider.screener.strategies`), values derived from bar ``t``'s own range
are safe to use as a signal — but a factor must never be computed from a rolling
window that includes ``t+1``. Two conventions enforce that here:

* breakout levels use ``shift(1)`` on the rolling maximum/minimum, so the
  current bar can never be compared against its own extreme;
* relative volume divides by the median of the *previous* ``volume_window``
  bars, not by a window centred on or including the current bar.

:func:`assert_factors_causal` makes the rule executable: it recomputes the
factors on the truncated prefix of the frame and asserts the overlapping values
are identical. A future leak fails that assertion.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import polars as pl

from ..indicators import compute_indicators
from ..indicators import warmup_of as indicators_warmup

FactorColumn = Literal[
    "log_ret_1",
    "log_ret_n",
    "roc_n",
    "sma_n",
    "zscore_sma",
    "atr_n",
    "atr_pct",
    "realized_vol_n",
    "rel_volume",
    "turnover",
    "vwap",
    "vwap_dev",
    "range_high_prev",
    "range_low_prev",
]

#: Базовый (исторический) набор: на него опираются отчёты и старые прогоны.
BASE_FACTOR_COLUMNS: tuple[str, ...] = (
    "log_ret_1",
    "log_ret_n",
    "roc_n",
    "sma_n",
    "zscore_sma",
    "atr_n",
    "atr_pct",
    "realized_vol_n",
    "rel_volume",
    "turnover",
    "vwap",
    "vwap_dev",
    "range_high_prev",
    "range_low_prev",
)

#: Индикаторы из :mod:`traider.indicators`, которые попадают в кадр факторов.
#: Одна формула на скринер и терминал — иначе «сигнал на графике» и «сигнал в
#: скринере» расходятся.
INDICATOR_FACTOR_COLUMNS: tuple[str, ...] = (
    "ema_8",
    "ema_12",
    "ema_21",
    "ema_26",
    "ema_50",
    "ema_stack",
    "trend_slope_20",
    "efficiency_ratio_20",
    "donchian_pos_20",
    "donchian_pos_55",
    "dist_high_20",
    "macd_pct",
    "macd_signal_pct",
    "macd_hist_pct",
    "rsi_7",
    "rsi_14",
    "stoch_k_14_3",
    "stoch_d_14_3",
    "roc_10",
    "autocorr_1_20",
    "atr_pct_14",
    "bb_pct_b_20",
    "bb_width_20",
    "bb_z_20",
    "keltner_pos_20",
    "parkinson_vol_20",
    "garman_klass_vol_20",
    "range_expansion_10",
    "gap_pct",
    "rel_volume_20",
    "rel_volume_tod",
    "vwap_z_20",
    "obv_slope_20",
    "cmf_20",
    "mfi_14",
    "force_index_13",
)

FACTOR_COLUMNS: tuple[str, ...] = (*BASE_FACTOR_COLUMNS, *INDICATOR_FACTOR_COLUMNS)

#: Набор индикаторов по умолчанию для кадра факторов.
DEFAULT_FACTOR_INDICATORS: tuple[str, ...] = INDICATOR_FACTOR_COLUMNS

_REQUIRED_INPUT = ("ts", "open", "high", "low", "close", "volume", "value")


@dataclass(frozen=True, slots=True)
class FactorParams:
    """Window configuration for :func:`compute_factors`."""

    return_window: int = 20
    momentum_window: int = 20
    zscore_window: int = 20
    atr_window: int = 14
    vol_window: int = 20
    volume_window: int = 20
    turnover_window: int = 20
    breakout_window: int = 20
    #: Дополнительные индикаторы из :mod:`traider.indicators`. По умолчанию
    #: включены: скринер и ресёрч должны видеть один и тот же набор. Отключение
    #: оставлено для воспроизведения старых прогонов.
    include_indicators: bool = True
    indicator_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "return_window",
            "momentum_window",
            "zscore_window",
            "atr_window",
            "vol_window",
            "volume_window",
            "turnover_window",
            "breakout_window",
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")

    @property
    def warmup_bars(self) -> int:
        """Bars that must precede the first usable factor row."""
        base = max(
            self.return_window,
            self.momentum_window,
            self.zscore_window,
            self.atr_window,
            self.vol_window,
            self.volume_window,
            self.turnover_window,
            self.breakout_window,
        ) + 1
        if not self.include_indicators:
            return base
        return max(base, indicators_warmup(self.indicator_ids or INDICATOR_FACTOR_COLUMNS))


def compute_factors(frame: pl.DataFrame, params: FactorParams | None = None) -> pl.DataFrame:
    """Return ``frame`` with every factor column appended (nulls during warm-up)."""
    cfg = params or FactorParams()
    _require_columns(frame)
    if frame.height == 0:
        return _with_empty_factor_columns(frame)

    df = frame.sort("ts")
    close = pl.col("close")
    log_ret_1 = (close / close.shift(1)).log()
    prev_close = close.shift(1)
    true_range = pl.max_horizontal(
        pl.col("high") - pl.col("low"),
        (pl.col("high") - prev_close).abs(),
        (pl.col("low") - prev_close).abs(),
    )

    sma = close.rolling_mean(window_size=cfg.zscore_window, min_samples=cfg.zscore_window)
    rolling_std = close.rolling_std(window_size=cfg.zscore_window, min_samples=cfg.zscore_window)

    # Session-scoped cumulative VWAP: cumulative traded value over cumulative
    # volume within one Moscow trading date. Both are known by bar ``t``'s close.
    local_date = pl.col("ts").dt.convert_time_zone("Europe/Moscow").dt.date()
    cum_value = pl.col("value").cum_sum().over(local_date)
    cum_volume = pl.col("volume").cum_sum().over(local_date)
    vwap = (
        pl.when(cum_volume > 0)
        .then(cum_value / cum_volume)
        .otherwise(close)
    )

    enriched = df.with_columns(
        log_ret_1.alias("log_ret_1"),
        (close / close.shift(cfg.return_window)).log().alias("log_ret_n"),
        (close / close.shift(cfg.momentum_window) - 1.0).alias("roc_n"),
        sma.alias("sma_n"),
        pl.when(rolling_std > 0)
        .then((close - sma) / rolling_std)
        .otherwise(None)
        .alias("zscore_sma"),
        true_range.rolling_mean(window_size=cfg.atr_window, min_samples=cfg.atr_window).alias("atr_n"),
        (
            true_range.rolling_mean(window_size=cfg.atr_window, min_samples=cfg.atr_window) / close
        ).alias("atr_pct"),
        log_ret_1.rolling_std(window_size=cfg.vol_window, min_samples=cfg.vol_window).alias(
            "realized_vol_n"
        ),
        # Previous-bars-only baseline: never includes the bar being scored.
        pl.when(
            pl.col("volume").shift(1).rolling_median(
                window_size=cfg.volume_window, min_samples=cfg.volume_window
            )
            > 0
        )
        .then(
            pl.col("volume")
            / pl.col("volume").shift(1).rolling_median(
                window_size=cfg.volume_window, min_samples=cfg.volume_window
            )
        )
        .otherwise(None)
        .alias("rel_volume"),
        pl.col("value")
        .rolling_mean(window_size=cfg.turnover_window, min_samples=cfg.turnover_window)
        .alias("turnover"),
        vwap.alias("vwap"),
        pl.when(vwap > 0).then(close / vwap - 1.0).otherwise(None).alias("vwap_dev"),
        pl.col("high")
        .rolling_max(window_size=cfg.breakout_window, min_samples=cfg.breakout_window)
        .shift(1)
        .alias("range_high_prev"),
        pl.col("low")
        .rolling_min(window_size=cfg.breakout_window, min_samples=cfg.breakout_window)
        .shift(1)
        .alias("range_low_prev"),
    )
    # Единый реестр индикаторов: те же формулы, что рисует терминал. Набор
    # отключается параметром, потому что старые прогоны и отчёты проверялись
    # на базовых 14 колонках.
    if cfg.include_indicators:
        enriched = compute_indicators(
            enriched,
            cfg.indicator_ids or DEFAULT_FACTOR_INDICATORS,
            keep_context=True,
        )
    return enriched


def factor_row_at(frame: pl.DataFrame, index: int) -> dict[str, object]:
    """Small helper for tests/debugging: factor values of one row."""
    if index < 0 or index >= frame.height:
        raise IndexError("row index out of range")
    row = frame.row(index, named=True)
    return {column: row.get(column) for column in FACTOR_COLUMNS}


def is_ready(row: dict[str, object], *, required: tuple[str, ...] = ("atr_n", "sma_n")) -> bool:
    """``True`` when every required factor is present and finite."""
    for column in required:
        value = row.get(column)
        if value is None:
            return False
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return False
    return True


def assert_factors_causal(
    frame: pl.DataFrame,
    params: FactorParams | None = None,
    *,
    probes: int = 5,
) -> None:
    """Assert that truncating the future never changes a past factor value.

    Truncation (rather than shuffling) is the strictest practical probe: if any
    rolling window reached forward, the prefix result and the full result would
    disagree at the truncation boundary. Raises :class:`AssertionError` on a leak.
    """
    if frame.height < 4:
        raise ValueError("need at least 4 bars to verify causality")
    full = compute_factors(frame, params)
    candidates = [
        max(2, frame.height * numerator // (probes + 1)) for numerator in range(1, probes + 1)
    ]
    for cut in sorted({value for value in candidates if 2 <= value < frame.height}):
        prefix = compute_factors(frame.head(cut), params)
        for column in FACTOR_COLUMNS:
            left = full.get_column(column).head(cut).to_list()
            right = prefix.get_column(column).to_list()
            for position, (a, b) in enumerate(zip(left, right, strict=True)):
                if a is None and b is None:
                    continue
                if a is None or b is None or not _close(a, b):
                    raise AssertionError(
                        f"future leak: factor {column!r} at row {position} changed when bars "
                        f"after index {cut - 1} were removed ({a!r} != {b!r})"
                    )


def _close(a: object, b: object) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) <= 1e-12 * max(1.0, abs(a), abs(b))
    return bool(a == b)


def _require_columns(frame: pl.DataFrame) -> None:
    missing = [column for column in _REQUIRED_INPUT if column not in frame.columns]
    if missing:
        raise ValueError(f"bars frame is missing columns: {missing}")


def _with_empty_factor_columns(frame: pl.DataFrame) -> pl.DataFrame:
    return frame.with_columns(
        [pl.lit(None, dtype=pl.Float64).alias(column) for column in FACTOR_COLUMNS]
    )


__all__ = [
    "FACTOR_COLUMNS",
    "FactorParams",
    "assert_factors_causal",
    "compute_factors",
    "factor_row_at",
    "is_ready",
]
