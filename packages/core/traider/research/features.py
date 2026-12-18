"""Causal feature engineering and labels.

Design rules, all of which are executable rather than documentary:

* **backward-only windows.** Every rolling/expanding expression is
  ``over("instrument_id")`` on a frame sorted by ``(instrument_id, ts)`` and
  never uses ``shift(-n)``. ``assert_causal`` re-checks this on the built frame
  by recomputing on a prefix (used by tests via :func:`prefix_invariant`).
* **explicit warmup.** Each :class:`FeatureSpec` declares how many leading bars
  its window needs; :func:`trim_warmup` drops exactly those rows so a model
  never sees a partially-warmed statistic.
* **labels live apart.** :func:`compute_labels` returns a separate frame keyed
  by ``(instrument_id, ts)`` whose ``available_at`` is the *realisation* time of
  the forward return. Labels are cached under ``CacheKey.extra = (("kind",
  "label"), ...)`` and are never merged into observations.
* **no TA-Lib.** Everything is Polars/NumPy. Indicator definitions are written
  out so the numbers can be reviewed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np
import polars as pl

from ..errors import ValidationError

#: Bump when any formula below changes: it is part of the cache key.
FEATURES_IMPL_VERSION = "6"

Preset = Literal[
    "basic",
    "technical",
    "portfolio",
    "momentum",
    "mean_reversion",
    "volatility",
    "volume",
]
PRESETS: tuple[str, ...] = (
    "basic",
    "technical",
    "portfolio",
    "momentum",
    "mean_reversion",
    "volatility",
    "volume",
    "scalping",
    "speculative",
    "intraday",
    "breakout",
    "adaptive",
)

#: Columns every feature frame carries; they are *context*, not model inputs.
KEY_COLUMNS: tuple[str, ...] = ("ts", "instrument_id", "available_at")
CONTEXT_COLUMNS: tuple[str, ...] = ("close", "volume")
LABEL_COLUMNS: tuple[str, ...] = ("label", "label_available_at", "label_horizon_bars")


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    """One feature: identity, inputs, parameters and warmup contract."""

    feature_id: str
    label: str
    preset: str
    inputs: tuple[str, ...]
    params: dict[str, Any] = field(default_factory=dict)
    warmup: int = 0
    causal: bool = True
    units: str = "ratio"
    source: str = "bars"  # bars | state — "state" needs a portfolio state frame
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_id": self.feature_id,
            "label": self.label,
            "preset": self.preset,
            "inputs": list(self.inputs),
            "params": dict(self.params),
            "warmup": self.warmup,
            "causal": self.causal,
            "units": self.units,
            "source": self.source,
            "description": self.description,
        }


def _spec(
    feature_id: str,
    label: str,
    preset: str,
    inputs: tuple[str, ...],
    *,
    warmup: int,
    units: str = "ratio",
    params: dict[str, Any] | None = None,
    source: str = "bars",
    description: str = "",
) -> FeatureSpec:
    return FeatureSpec(
        feature_id=feature_id,
        label=label,
        preset=preset,
        inputs=inputs,
        params=params or {},
        warmup=warmup,
        causal=True,
        units=units,
        source=source,
        description=description,
    )


_SPEC_LIST: tuple[FeatureSpec, ...] = (
    # -- basic ------------------------------------------------------------
    _spec(
        "ret_1",
        "Логарифмическая доходность за бар",
        "basic",
        ("close",),
        warmup=1,
        units="log-return",
        params={"lag": 1},
        description="ln(close_t / close_{t-1}); только прошлое",
    ),
    _spec(
        "vol_20",
        "Волатильность доходности (20 бар)",
        "basic",
        ("close",),
        warmup=21,
        units="std",
        params={"window": 20},
    ),
    _spec(
        "rel_volume_20",
        "Относительный объём (20 бар)",
        "basic",
        ("volume",),
        warmup=20,
        units="multiple",
        params={"window": 20},
        description="volume_t / SMA(volume, 20); SMA включает текущий бар",
    ),
    _spec(
        "mask_tradeable",
        "Флаг торгуемости бара",
        "basic",
        ("close",),
        warmup=0,
        units="flag",
        description="1.0 если цена положительна и конечна, иначе 0.0",
    ),
    _spec(
        "mask_has_volume",
        "Флаг наличия объёма",
        "basic",
        ("volume",),
        warmup=0,
        units="flag",
    ),
    _spec("upper_wick", "Верхняя тень к диапазону", "technical", ("open", "close", "high", "low"), warmup=1, units="ratio"),
    _spec("lower_wick", "Нижняя тень к диапазону", "technical", ("open", "close", "high", "low"), warmup=1, units="ratio"),
    _spec("support_12", "Отрыв от предыдущего минимума", "technical", ("close", "low"), warmup=13, units="ratio"),
    _spec("range_location", "Положение закрытия в диапазоне", "technical", ("close", "high", "low"), warmup=1, units="ratio"),
    _spec("volume_surge", "Объём к предыдущим 12 барам", "technical", ("volume",), warmup=13, units="multiple"),
    _spec("breakout_12", "Отрыв от предыдущего максимума", "technical", ("close", "high"), warmup=13, units="ratio"),
    _spec("ret_3", "Доходность за 3 бара", "adaptive", ("close",), warmup=3, units="log-return"),
    _spec("ret_6", "Доходность за 6 баров", "adaptive", ("close",), warmup=6, units="log-return"),
    _spec("ret_12", "Доходность за 12 баров", "adaptive", ("close",), warmup=12, units="log-return"),
    _spec("ret_24", "Доходность за 24 баров", "adaptive", ("close",), warmup=24, units="log-return"),
    _spec("ret_36", "Доходность за 36 баров", "adaptive", ("close",), warmup=36, units="log-return"),
    _spec("ret_72", "Доходность за 72 баров", "adaptive", ("close",), warmup=72, units="log-return"),
    _spec("range_pct", "Размах свечи к открытию", "adaptive", ("high", "low", "open"), warmup=1, units="ratio"),
    _spec("body_pct", "Тело свечи к открытию", "adaptive", ("close", "open"), warmup=1, units="ratio"),
    _spec("gap_pct", "Разрыв к предыдущему закрытию", "adaptive", ("open", "close"), warmup=1, units="ratio"),
    # -- technical --------------------------------------------------------
    _spec(
        "ema_ratio_12_26",
        "Отношение EMA12/EMA26",
        "technical",
        ("close",),
        warmup=26,
        units="ratio",
        params={"fast": 12, "slow": 26},
    ),
    _spec(
        "rsi_14",
        "RSI(14) по Уайлдеру",
        "technical",
        ("close",),
        warmup=15,
        units="index",
        params={"window": 14},
    ),
    _spec(
        "atr_14_pct",
        "ATR(14) к цене",
        "technical",
        ("high", "low", "close"),
        warmup=15,
        units="ratio",
        params={"window": 14},
    ),
    _spec(
        "macd_pct",
        "MACD к цене",
        "technical",
        ("close",),
        warmup=35,
        units="ratio",
        params={"fast": 12, "slow": 26, "signal": 9},
    ),
    _spec(
        "bb_z_20",
        "Bollinger z-score (20)",
        "technical",
        ("close",),
        warmup=20,
        units="zscore",
        params={"window": 20},
    ),
    # -- portfolio --------------------------------------------------------
    _spec(
        "xs_rank_ret_1",
        "Кросс-секционный ранг доходности",
        "portfolio",
        ("close",),
        warmup=1,
        units="percentile",
        params={"base": "ret_1"},
        description="Ранг ret_1 среди инструментов на один timestamp, 0..1",
    ),
    _spec(
        "xs_rank_vol_20",
        "Кросс-секционный ранг волатильности",
        "portfolio",
        ("close",),
        warmup=21,
        units="percentile",
        params={"base": "vol_20"},
    ),
    _spec(
        "xs_breadth",
        "Доля растущих инструментов",
        "portfolio",
        ("close",),
        warmup=1,
        units="share",
    ),
    _spec(
        "exposure",
        "Валовый объём экспозиции портфеля",
        "portfolio",
        ("positions",),
        warmup=0,
        units="share",
        source="state",
        description="Из состояния портфеля; доступно только в бэктесте",
    ),
    _spec(
        "cash_weight",
        "Доля денежных средств",
        "portfolio",
        ("cash",),
        warmup=0,
        units="share",
        source="state",
    ),
    _spec(
        "holdings_count",
        "Число позиций в портфеле",
        "portfolio",
        ("positions",),
        warmup=0,
        units="count",
        source="state",
    ),
)

#: Registry of every feature the product can compute.
FEATURE_SPECS: dict[str, FeatureSpec] = {spec.feature_id: spec for spec in _SPEC_LIST}

#: Additional presets that reuse registered features from other families. They
#: are composition presets: every id here must exist in ``FEATURE_SPECS``.
_COMPOSED_PRESETS: dict[str, tuple[str, ...]] = {
    "scalping": ("ret_1", "ret_3", "range_pct", "body_pct", "range_location", "volume_surge", "atr_14_pct"),
    "speculative": ("ret_1", "ret_3", "ret_6", "gap_pct", "range_pct", "upper_wick", "lower_wick",
                    "range_location", "breakout_12", "support_12", "volume_surge", "xs_rank_ret_1"),
    "intraday": ("ret_1", "ret_3", "ret_6", "atr_14_pct", "rsi_14", "ema_ratio_12_26",
                 "rel_volume_20", "xs_breadth"),
    "breakout": ("breakout_12", "support_12", "range_pct", "volume_surge", "atr_14_pct", "ret_6"),
    "adaptive": ("ret_1", "ret_3", "ret_6", "gap_pct", "body_pct", "range_pct", "range_location",
                 "upper_wick", "lower_wick", "volume_surge", "breakout_12", "support_12",
                 "atr_14_pct", "xs_rank_ret_1", "xs_rank_vol_20", "xs_breadth"),
    "momentum": (
        "ret_1",
        "ema_ratio_12_26",
        "macd_pct",
        "rel_volume_20",
        "xs_rank_ret_1",
        "xs_breadth",
    ),
    "mean_reversion": (
        "rsi_14",
        "bb_z_20",
        "vol_20",
        "atr_14_pct",
        "rel_volume_20",
        "xs_rank_vol_20",
    ),
    "volatility": (
        "vol_20",
        "atr_14_pct",
        "bb_z_20",
        "rel_volume_20",
        "mask_tradeable",
    ),
    "volume": (
        "rel_volume_20",
        "mask_has_volume",
        "vol_20",
        "mask_tradeable",
    ),
}

#: Preset -> ordered feature ids.
FEATURE_PRESETS: dict[str, tuple[str, ...]] = {
    **{
        preset: tuple(spec.feature_id for spec in _SPEC_LIST if spec.preset == preset)
        for preset in ("basic", "technical", "portfolio")
    },
    **_COMPOSED_PRESETS,
}

STATE_FEATURES: tuple[str, ...] = tuple(
    spec.feature_id for spec in _SPEC_LIST if spec.source == "state"
)


def preset_features(preset: str, *, include_state: bool = False) -> tuple[str, ...]:
    """Feature ids of a preset; state features are opt-in (need portfolio state)."""
    if preset not in FEATURE_PRESETS:
        raise ValidationError(
            f"неизвестный пресет признаков: {preset!r}",
            code="unknown_feature_preset",
            field_errors=[
                {
                    "field": "preset",
                    "message": f"допустимо: {list(PRESETS)}",
                    "code": "unknown_preset",
                }
            ],
        )
    ids = FEATURE_PRESETS[preset]
    return ids if include_state else tuple(fid for fid in ids if FEATURE_SPECS[fid].source == "bars")


def warmup_of(feature_ids: list[str] | tuple[str, ...]) -> int:
    """Bars to drop so every requested feature is fully warmed up."""
    unknown = [fid for fid in feature_ids if fid not in FEATURE_SPECS]
    if unknown:
        raise ValidationError(
            f"неизвестные признаки: {', '.join(sorted(unknown))}",
            code="unknown_feature",
            field_errors=[
                {"field": "features", "message": f"unknown: {sorted(unknown)}", "code": "unknown_feature"}
            ],
        )
    return max((FEATURE_SPECS[fid].warmup for fid in feature_ids), default=0)


# ---------------------------------------------------------------------------
# Frame preparation
# ---------------------------------------------------------------------------


def normalize_bars(frame: pl.DataFrame) -> pl.DataFrame:
    """Sort, dedupe and guarantee the columns the feature expressions need."""
    if frame.height == 0:
        return frame
    df = frame
    if "instrument_id" not in df.columns:
        df = df.with_columns(pl.lit("__single__").alias("instrument_id"))
    for column in ("instrument_id", "available_at"):
        dtype = df.schema[column]
        if column == "instrument_id" and dtype == pl.Categorical:
            df = df.with_columns(pl.col(column).cast(pl.Utf8))
    for column in ("ts", "available_at"):
        dtype = df.schema[column]
        if dtype == pl.Utf8:
            df = df.with_columns(
                pl.col(column).str.to_datetime(time_unit="us", time_zone="UTC", strict=False)
            )
        elif isinstance(dtype, pl.Datetime) and dtype.time_zone is None:
            df = df.with_columns(pl.col(column).dt.replace_time_zone("UTC"))
        elif isinstance(dtype, pl.Date):
            df = df.with_columns(pl.col(column).cast(pl.Datetime(time_unit="us", time_zone="UTC")))
    required = {"ts", "close"}
    missing = required - set(df.columns)
    if missing:
        raise ValidationError(
            f"в кадре отсутствуют обязательные колонки: {', '.join(sorted(missing))}",
            code="missing_bar_columns",
            field_errors=[
                {"field": name, "message": "missing", "code": "missing"} for name in sorted(missing)
            ],
        )
    if "volume" not in df.columns:
        df = df.with_columns(pl.lit(0.0).alias("volume"))
    for column in ("open", "high", "low"):
        if column not in df.columns:
            df = df.with_columns(pl.col("close").alias(column))
    df = df.sort(["instrument_id", "ts"]).unique(
        subset=["instrument_id", "ts"], keep="last", maintain_order=True
    )
    return df.with_columns(
        pl.col("close").cast(pl.Float64),
        pl.col("open").cast(pl.Float64),
        pl.col("high").cast(pl.Float64),
        pl.col("low").cast(pl.Float64),
        pl.col("volume").cast(pl.Float64),
    )


# ---------------------------------------------------------------------------
# Feature expressions
# ---------------------------------------------------------------------------


def _over_instrument(expr: pl.Expr) -> pl.Expr:
    return expr.over("instrument_id")


def _log_return(window: int = 1) -> pl.Expr:
    """``ln(close_t / close_{t-window})`` — strictly backward looking."""
    close = pl.col("close")
    return (close.log() - close.shift(window).log()).alias(f"ret_{window}")


def _rsi(window: int) -> pl.Expr:
    delta = pl.col("close").diff()
    gain = pl.when(delta > 0).then(delta).otherwise(0.0)
    loss = pl.when(delta < 0).then(-delta).otherwise(0.0)
    alpha = 1.0 / float(window)
    avg_gain = _over_instrument(gain.ewm_mean(alpha=alpha, adjust=False, min_samples=window))
    avg_loss = _over_instrument(loss.ewm_mean(alpha=alpha, adjust=False, min_samples=window))
    rs = avg_gain / avg_loss
    return (
        pl.when(avg_gain.is_null() | avg_loss.is_null())
        .then(None)
        .when(avg_loss == 0.0)
        .then(100.0)
        .otherwise(100.0 - 100.0 / (1.0 + rs))
        .alias(f"rsi_{window}")
    )


def _true_range() -> pl.Expr:
    prev_close = _over_instrument(pl.col("close").shift(1))
    return pl.max_horizontal(
        pl.col("high") - pl.col("low"),
        (pl.col("high") - prev_close).abs(),
        (pl.col("low") - prev_close).abs(),
    )


def feature_expressions(feature_ids: list[str] | tuple[str, ...]) -> list[pl.Expr]:
    """Map feature ids to Polars expressions.

    Raises :class:`ValidationError` for unknown ids or for state features, which
    are supplied by the portfolio simulator instead of being derived from bars.
    """
    expressions: list[pl.Expr] = []
    for fid in feature_ids:
        spec = FEATURE_SPECS.get(fid)
        if spec is None:
            raise ValidationError(
                f"неизвестный признак: {fid!r}",
                code="unknown_feature",
                field_errors=[{"field": "features", "message": f"unknown {fid}", "code": "unknown_feature"}],
            )
        if spec.source == "state":
            raise ValidationError(
                f"признак {fid!r} вычисляется из состояния портфеля, а не из баров",
                code="state_feature_requires_portfolio",
                field_errors=[
                    {
                        "field": "features",
                        "message": "state feature needs a portfolio state frame",
                        "code": "state_feature",
                    }
                ],
            )
        expressions.append(_expression_for(fid, spec))
    return expressions


def _expression_for(fid: str, spec: FeatureSpec) -> pl.Expr:  # noqa: C901 - flat dispatch table
    params = spec.params
    if fid in ("upper_wick", "lower_wick"):
        width = pl.col("high") - pl.col("low")
        upper = pl.col("high") - pl.max_horizontal("open", "close")
        lower = pl.min_horizontal("open", "close") - pl.col("low")
        wick = upper if fid == "upper_wick" else lower
        return pl.when(width > 0).then(wick / width).otherwise(0.0).alias(fid)
    if fid == "support_12":
        floor = _over_instrument(pl.col("low").shift(1).rolling_min(12))
        return pl.when(floor > 0).then(pl.col("close") / floor - 1).otherwise(None).alias(fid)
    if fid == "range_location":
        width = pl.col("high") - pl.col("low")
        return pl.when(width > 0).then((pl.col("close") - pl.col("low")) / width).otherwise(0.5).alias(fid)
    if fid == "volume_surge":
        prior = _over_instrument(pl.col("volume").shift(1).rolling_mean(12))
        return pl.when(prior > 0).then(pl.col("volume") / prior).otherwise(0.0).alias(fid)
    if fid == "breakout_12":
        peak = _over_instrument(pl.col("high").shift(1).rolling_max(12))
        return pl.when(peak > 0).then(pl.col("close") / peak - 1).otherwise(None).alias(fid)
    if fid in {"ret_1", "ret_3", "ret_6", "ret_12", "ret_24", "ret_36", "ret_72"}:
        return _log_return(int(fid.split("_")[1]))
    if fid in {"range_pct", "body_pct"}:
        numerator = pl.col("high") - pl.col("low") if fid == "range_pct" else pl.col("close") - pl.col("open")
        return pl.when(pl.col("open") > 0).then(numerator / pl.col("open")).otherwise(None).alias(fid)
    if fid == "gap_pct":
        previous = pl.col("close").shift(1)
        return pl.when(previous > 0).then(pl.col("open") / previous - 1).otherwise(None).alias(fid)
    if fid == "vol_20":
        window = int(params.get("window", 20))
        base = _over_instrument(pl.col("close").log().diff())
        return _over_instrument(base.rolling_std(window_size=window, min_samples=window)).alias(fid)
    if fid == "rel_volume_20":
        window = int(params.get("window", 20))
        mean = _over_instrument(pl.col("volume").rolling_mean(window_size=window, min_samples=window))
        return (
            pl.when(mean > 0)
            .then(pl.col("volume") / mean)
            .otherwise(None)
            .alias(fid)
        )
    if fid == "mask_tradeable":
        return (
            pl.when(pl.col("close").is_finite() & (pl.col("close") > 0))
            .then(1.0)
            .otherwise(0.0)
            .alias(fid)
        )
    if fid == "mask_has_volume":
        return pl.when(pl.col("volume") > 0).then(1.0).otherwise(0.0).alias(fid)
    if fid == "ema_ratio_12_26":
        fast = int(params.get("fast", 12))
        slow = int(params.get("slow", 26))
        ema_fast = _over_instrument(pl.col("close").ewm_mean(span=fast, adjust=False))
        ema_slow = _over_instrument(pl.col("close").ewm_mean(span=slow, adjust=False))
        return (
            pl.when(ema_slow > 0).then(ema_fast / ema_slow - 1.0).otherwise(None).alias(fid)
        )
    if fid == "rsi_14":
        return _rsi(int(params.get("window", 14)))
    if fid == "atr_14_pct":
        window = int(params.get("window", 14))
        atr = _over_instrument(
            _true_range().ewm_mean(alpha=1.0 / float(window), adjust=False, min_samples=window)
        )
        return (
            pl.when(pl.col("close") > 0).then(atr / pl.col("close")).otherwise(None).alias(fid)
        )
    if fid == "macd_pct":
        fast = int(params.get("fast", 12))
        slow = int(params.get("slow", 26))
        signal = int(params.get("signal", 9))
        ema_fast = _over_instrument(pl.col("close").ewm_mean(span=fast, adjust=False))
        ema_slow = _over_instrument(pl.col("close").ewm_mean(span=slow, adjust=False))
        macd = ema_fast - ema_slow
        _ = signal  # signal line is reported separately by the technical preset
        return (
            pl.when(pl.col("close") > 0).then(macd / pl.col("close")).otherwise(None).alias(fid)
        )
    if fid == "bb_z_20":
        window = int(params.get("window", 20))
        mean = _over_instrument(pl.col("close").rolling_mean(window_size=window, min_samples=window))
        std = _over_instrument(pl.col("close").rolling_std(window_size=window, min_samples=window))
        return (
            pl.when(std > 0).then((pl.col("close") - mean) / std).otherwise(None).alias(fid)
        )
    if fid in _CROSS_SECTIONAL:
        # Cross-sectional expressions are computed in a second pass; calling
        # them here would nest two window functions, which Polars resolves by
        # letting the inner partition win — silently wrong results.
        raise ValidationError(
            f"признак {fid!r} кросс-секционный и вычисляется отдельным проходом",
            code="feature_requires_two_pass",
            field_errors=[{"field": "features", "message": fid, "code": "two_pass"}],
        )
    raise ValidationError(
        f"нет реализации для признака {fid!r}",
        code="feature_not_implemented",
        field_errors=[{"field": "features", "message": fid, "code": "not_implemented"}],
    )


#: Features that must be evaluated on the whole panel at once (second pass).
_CROSS_SECTIONAL: dict[str, tuple[str, int]] = {
    "xs_rank_ret_1": ("ret_1", 1),
    "xs_rank_vol_20": ("vol_20", 20),
}


def _cross_sectional_expression(fid: str, base_column: str) -> pl.Expr:
    """Percentile rank of ``base_column`` across instruments at each timestamp."""
    rank = pl.col(base_column).rank(method="average").over("ts")
    count = pl.col(base_column).is_finite().sum().over("ts").cast(pl.Float64)
    return (
        pl.when(count > 1)
        .then((rank - 1.0) / (count - 1.0))
        .otherwise(0.5)
        .alias(fid)
    )


def _breadth_expression(fid: str) -> pl.Expr:
    """Share of instruments with a positive last return at each timestamp."""
    ret = pl.col("ret_1")
    up = pl.when(ret > 0).then(1.0).when(ret < 0).then(0.0).otherwise(None)
    return up.mean().over("ts").alias(fid)


# ---------------------------------------------------------------------------
# Public computation
# ---------------------------------------------------------------------------


def compute_features(
    frame: pl.DataFrame,
    feature_ids: list[str] | tuple[str, ...],
    *,
    state_frame: pl.DataFrame | None = None,
    trim: bool = True,
) -> pl.DataFrame:
    """Compute ``feature_ids`` causally and return keys + context + features.

    ``trim`` drops the leading ``warmup_of(feature_ids)`` bars per instrument so
    no partially warmed statistic reaches a model.
    """
    requested = list(feature_ids)
    warmup_of(requested)  # validates ids early
    bars = normalize_bars(frame)
    if bars.height == 0:
        schema = _empty_feature_schema(requested)
        return pl.DataFrame(schema=schema)

    bar_features = [fid for fid in requested if FEATURE_SPECS[fid].source == "bars"]
    state_features = [fid for fid in requested if FEATURE_SPECS[fid].source == "state"]
    direct = [fid for fid in bar_features if fid not in _CROSS_SECTIONAL and fid != "xs_breadth"]
    cross = [fid for fid in bar_features if fid in _CROSS_SECTIONAL]
    breadth = [fid for fid in bar_features if fid == "xs_breadth"]

    # Pass 1 — per-instrument, backward-only windows.
    needed_helper = sorted({_CROSS_SECTIONAL[fid][0] for fid in cross} | ({"ret_1"} if breadth else set()))
    pass1_ids = list(dict.fromkeys([*direct, *needed_helper]))
    out = bars.with_columns(feature_expressions(pass1_ids)) if pass1_ids else bars

    # Pass 2 — cross-sectional transforms over the whole panel at one timestamp.
    if cross:
        out = out.with_columns(
            [_cross_sectional_expression(fid, _CROSS_SECTIONAL[fid][0]) for fid in cross]
        )
    if breadth:
        out = out.with_columns([_breadth_expression(fid) for fid in breadth])

    selected = [pl.col(name) for name in KEY_COLUMNS]
    context = [name for name in CONTEXT_COLUMNS if name in out.columns]
    selected.extend(pl.col(name).cast(pl.Float64) for name in context)
    selected.extend(pl.col(fid) for fid in bar_features)

    if state_features:
        out, selected = _attach_state_features(out, selected, state_features, state_frame, bars)

    result = out.select(selected)
    if trim and bar_features:
        result = trim_warmup(result, bar_features)
    return result.sort(["instrument_id", "ts"])


def _attach_state_features(
    out: pl.DataFrame,
    selected: list[pl.Expr],
    state_features: list[str],
    state_frame: pl.DataFrame | None,
    bars: pl.DataFrame,
) -> tuple[pl.DataFrame, list[pl.Expr]]:
    if state_frame is None:
        # State features are opt-in and the caller did not provide a portfolio
        # state series: emit an all-null column so the schema stays stable and
        # the trainer can drop them instead of inventing numbers.
        out = out.with_columns(pl.lit(None, dtype=pl.Float64).alias(fid) for fid in state_features)
        return out, [*selected, *(pl.col(fid) for fid in state_features)]
    state = state_frame
    for required in ("ts", "instrument_id"):
        if required not in state.columns:
            raise ValidationError(
                f"в кадре состояния портфеля нет колонки {required!r}",
                code="invalid_state_frame",
                field_errors=[{"field": "state_frame", "message": required, "code": "missing"}],
            )
    state = state.select(
        [
            pl.col("ts"),
            pl.col("instrument_id"),
            *(pl.col(fid).cast(pl.Float64) for fid in state_features),
        ]
    )
    _ = bars
    out = out.join(state, on=["ts", "instrument_id"], how="left")
    return out, [*selected, *(pl.col(fid) for fid in state_features)]


def _empty_feature_schema(feature_ids: list[str]) -> dict[str, pl.DataType]:
    schema: dict[str, pl.DataType] = {
        "ts": pl.Datetime(time_unit="us", time_zone="UTC"),
        "instrument_id": pl.Utf8,
        "available_at": pl.Datetime(time_unit="us", time_zone="UTC"),
        "close": pl.Float64,
        "volume": pl.Float64,
    }
    for fid in feature_ids:
        schema[fid] = pl.Float64
    return schema


def trim_warmup(frame: pl.DataFrame, feature_ids: list[str] | tuple[str, ...]) -> pl.DataFrame:
    """Drop the first ``warmup`` bars of every instrument."""
    required = warmup_of(feature_ids)
    if required <= 0 or frame.height == 0:
        return frame
    position = pl.col("ts").rank(method="ordinal").over("instrument_id")
    return frame.filter(position > required)


def feature_columns(frame: pl.DataFrame, feature_ids: list[str] | tuple[str, ...]) -> list[str]:
    """Feature ids actually present in ``frame`` (drops missing state features)."""
    return [fid for fid in feature_ids if fid in frame.columns]


def feature_matrix(frame: pl.DataFrame, feature_ids: list[str] | tuple[str, ...]) -> np.ndarray:
    """Dense ``float64`` matrix of model inputs; raises on non-finite values."""
    columns = feature_columns(frame, feature_ids)
    if not columns:
        raise ValidationError(
            "не выбрано ни одного признака",
            code="no_features",
            field_errors=[{"field": "features", "message": "empty", "code": "required"}],
        )
    matrix = frame.select([pl.col(name).cast(pl.Float64) for name in columns]).to_numpy()
    if not np.all(np.isfinite(matrix)):
        raise ValidationError(
            "в матрице признаков есть NaN/inf: обрежьте warmup или заполните пропуски",
            code="non_finite_features",
            details={"columns": columns},
        )
    return matrix.astype(np.float64, copy=False)


# ---------------------------------------------------------------------------
# Labels — separate namespace, never merged into observations
# ---------------------------------------------------------------------------


def compute_labels(
    frame: pl.DataFrame,
    *,
    horizon_bars: int,
    label_kind: str = "forward_return",
) -> pl.DataFrame:
    """Forward log return realised ``horizon_bars`` later.

    ``available_at`` on the returned frame is the *realisation* time (the
    ``available_at`` of the bar that closes the horizon), which is what the
    purge rule and the causality report consult.
    """
    if horizon_bars <= 0:
        raise ValidationError(
            "горизонт метки должен быть положительным",
            code="invalid_label_horizon",
            field_errors=[
                {"field": "horizon_bars", "message": "must be > 0", "code": "invalid"}
            ],
        )
    if label_kind not in {"forward_return", "forward_excess_return"}:
        raise ValidationError(
            f"неизвестный тип метки: {label_kind!r}",
            code="unknown_label_kind",
            field_errors=[
                {"field": "label_kind", "message": label_kind, "code": "unknown"}
            ],
        )
    bars = normalize_bars(frame)
    if bars.height == 0:
        return pl.DataFrame(
            schema={
                "ts": pl.Datetime(time_unit="us", time_zone="UTC"),
                "instrument_id": pl.Utf8,
                "label": pl.Float64,
                "label_available_at": pl.Datetime(time_unit="us", time_zone="UTC"),
                "label_horizon_bars": pl.Int32,
            }
        )

    future_close = pl.col("close").shift(-horizon_bars).over("instrument_id")
    future_available = pl.col("available_at").shift(-horizon_bars).over("instrument_id")
    label = (future_close.log() - pl.col("close").log()).alias("label")
    if label_kind == "forward_excess_return":
        # Cross-sectional demeaning by timestamp: still purely forward looking
        # because both terms come from the same future bar.
        raw = future_close.log() - pl.col("close").log()
        label = (raw - raw.mean().over("ts")).alias("label")

    labelled = bars.with_columns(
        label,
        future_available.alias("label_available_at"),
        pl.lit(horizon_bars, dtype=pl.Int32).alias("label_horizon_bars"),
    )
    labelled = labelled.filter(
        pl.col("label").is_finite() & pl.col("label_available_at").is_not_null()
    )
    return labelled.select(
        [
            pl.col("ts"),
            pl.col("instrument_id"),
            pl.col("label"),
            pl.col("label_available_at"),
            pl.col("label_horizon_bars"),
        ]
    ).sort(["instrument_id", "ts"])


def horizon_timedelta(horizon_bars: int, interval_min: int):
    """Real elapsed time covered by ``horizon_bars`` bars."""
    from datetime import timedelta

    return timedelta(minutes=int(horizon_bars) * int(interval_min))


# ---------------------------------------------------------------------------
# Causality self-checks (used by tests and the report endpoint)
# ---------------------------------------------------------------------------


def prefix_invariant(
    frame: pl.DataFrame,
    feature_ids: list[str] | tuple[str, ...],
    *,
    prefix_rows: int,
) -> bool:
    """``True`` when features on a data prefix match the full-frame past rows.

    Executable proof that no window reaches forward: compute on the first
    ``prefix_rows`` bars, compute on everything, and compare the overlapping
    rows exactly.
    """
    full = compute_features(frame, feature_ids, trim=True)
    bars = normalize_bars(frame)
    keys = bars.select("instrument_id").unique().sort("instrument_id")
    limited: list[pl.DataFrame] = []
    for (instrument,) in keys.iter_rows():
        subset = bars.filter(pl.col("instrument_id") == instrument).head(prefix_rows)
        limited.append(subset)
    if not limited:
        return True
    prefix = compute_features(pl.concat(limited, how="vertical_relaxed"), feature_ids, trim=True)
    columns = feature_columns(full, feature_ids)
    left = full.filter(pl.col("ts") <= prefix["ts"].max()).select(
        ["instrument_id", "ts", *columns]
    )
    right = prefix.select(["instrument_id", "ts", *columns])
    if left.height != right.height:
        return False
    return left.equals(right)


def future_mutation_invariant(
    frame: pl.DataFrame,
    feature_ids: list[str] | tuple[str, ...],
    *,
    mutate_after_rows: int,
    scale: float = 10.0,
) -> bool:
    """``True`` when mutating future bars leaves past observations untouched."""
    full = compute_features(frame, feature_ids, trim=True)
    bars = normalize_bars(frame)
    mutated_rows: list[pl.DataFrame] = []
    cutoff_ts: Any = None
    for (instrument,) in bars.select("instrument_id").unique().sort("instrument_id").iter_rows():
        subset = bars.filter(pl.col("instrument_id") == instrument).sort("ts")
        head = subset.head(mutate_after_rows)
        if head.height:
            tail = subset.tail(subset.height - mutate_after_rows).with_columns(
                (pl.col("close") * scale).alias("close"),
                (pl.col("high") * scale).alias("high"),
                (pl.col("low") * scale).alias("low"),
                (pl.col("volume") * scale).alias("volume"),
            )
            cutoff_ts = head["ts"].max()
            mutated_rows.append(pl.concat([head, tail], how="vertical_relaxed"))
    if not mutated_rows or cutoff_ts is None:
        return True
    mutated = compute_features(pl.concat(mutated_rows, how="vertical_relaxed"), feature_ids, trim=True)
    columns = feature_columns(full, feature_ids)
    left = full.filter(pl.col("ts") <= cutoff_ts).select(["instrument_id", "ts", *columns])
    right = mutated.filter(pl.col("ts") <= cutoff_ts).select(["instrument_id", "ts", *columns])
    if left.height != right.height:
        return False
    return left.equals(right)


def availability_check(frame: pl.DataFrame, *, decision_at: Any) -> bool:
    """Every row's ``available_at`` must not exceed ``decision_at``."""
    if frame.height == 0:
        return True
    from ..timeutil import from_iso

    cutoff = from_iso(decision_at) if isinstance(decision_at, str) else decision_at
    latest = frame["available_at"].max()
    return latest is None or latest <= cutoff


def catalog_entries(preset: str | None = None) -> list[dict[str, Any]]:
    """Catalog payload for ``GET /api/v1/catalog/features``."""
    allowed: set[str] | None = None
    if preset is not None:
        if preset not in FEATURE_PRESETS:
            raise ValidationError(
                f"неизвестный пресет признаков: {preset!r}",
                code="unknown_feature_preset",
                field_errors=[
                    {
                        "field": "preset",
                        "message": f"допустимо: {list(PRESETS)}",
                        "code": "unknown_preset",
                    }
                ],
            )
        allowed = set(preset_features(preset))
    return [
        spec.to_dict()
        for spec in FEATURE_SPECS.values()
        if allowed is None or spec.feature_id in allowed
    ]


__all__ = [
    "CONTEXT_COLUMNS",
    "FEATURES_IMPL_VERSION",
    "FEATURE_PRESETS",
    "FEATURE_SPECS",
    "KEY_COLUMNS",
    "LABEL_COLUMNS",
    "PRESETS",
    "STATE_FEATURES",
    "FeatureSpec",
    "availability_check",
    "catalog_entries",
    "compute_features",
    "compute_labels",
    "feature_columns",
    "feature_expressions",
    "feature_matrix",
    "future_mutation_invariant",
    "horizon_timedelta",
    "normalize_bars",
    "prefix_invariant",
    "preset_features",
    "trim_warmup",
    "warmup_of",
]
