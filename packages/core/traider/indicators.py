"""Единый реестр технических индикаторов.

Зачем отдельный модуль
----------------------
До этого индикаторы были размазаны по трём местам: ``research/features.py``
(для моделей), ``screener/factors.py`` (для правил скринера) и фронтенд рисовал
свои собственные линии на графике. Один и тот же RSI считался по трём разным
формулам, поэтому «сигнал на графике» и «сигнал в скринере» могли расходиться.
Здесь формулы объявлены один раз и используются всеми потребителями.

Правила причинности (те же, что в ресёрче)
------------------------------------------
* все окна — только назад: никаких ``shift(-n)``;
* значения агрегируются ``over("instrument_id")`` на отсортированном кадре;
* индикатор, которому нужен объём торгов за сессию (VWAP), считает накопление
  внутри московской торговой даты, а не по всему ряду;
* ``min_samples`` равен длине окна: недогретые строки дают ``null``, а не
  «примерно верное» число. Потребитель отсекает такие строки сам.

Единицы измерения
-----------------
Всё, что имеет размерность цены, нормировано на цену (``_pct``): сравнивать
ATR в рублях у SBER и у третьего эшелона бессмысленно. Осицилляторы
(RSI, %B, позиция в канале) возвращаются в своих естественных пределах.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

import polars as pl

from .errors import ValidationError

#: Версия формул. Входит в ключ кэша и в отчёт прогона: если формула меняется,
#: старые артефакты не должны считаться совместимыми.
INDICATORS_IMPL_VERSION = "1"

#: Колонки, без которых индикаторы не считаются.
REQUIRED_BAR_COLUMNS: tuple[str, ...] = ("ts", "open", "high", "low", "close", "volume")


@dataclass(frozen=True, slots=True)
class IndicatorSpec:
    """Описание одного индикатора для каталога и UI.

    ``panel`` говорит графику, куда рисовать линию: поверх свечей
    (``overlay``) или отдельной панелью (``oscillator``). ``bands`` —
    горизонтальные уровни панели (RSI 30/70, %B 0/1), их рисует терминал.
    """

    indicator_id: str
    label: str
    group: str
    params: dict[str, Any] = field(default_factory=dict)
    warmup: int = 1
    panel: str = "oscillator"  # overlay | oscillator
    units: str = "ratio"
    bands: tuple[float, ...] = ()
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "indicator_id": self.indicator_id,
            "label": self.label,
            "group": self.group,
            "panel": self.panel,
            "units": self.units,
            "warmup": int(self.warmup),
            "params": dict(self.params),
            "description": self.description,
        }
        if self.bands:
            payload["bands"] = [float(value) for value in self.bands]
        return payload


def _spec(
    indicator_id: str,
    label: str,
    group: str,
    *,
    warmup: int,
    params: dict[str, Any] | None = None,
    panel: str = "oscillator",
    units: str = "ratio",
    bands: tuple[float, ...] = (),
    description: str = "",
) -> IndicatorSpec:
    return IndicatorSpec(
        indicator_id=indicator_id,
        label=label,
        group=group,
        params=params or {},
        warmup=warmup,
        panel=panel,
        units=units,
        bands=bands,
        description=description,
    )


INDICATOR_CATALOG: tuple[IndicatorSpec, ...] = (
    # ---- тренд -------------------------------------------------------------
    _spec(
        "sma_20",
        "SMA(20) к цене",
        "trend",
        warmup=20,
        params={"window": 20},
        description="close / SMA(20) − 1: расстояние до средней в долях цены",
    ),
    _spec(
        "ema_8",
        "EMA(8) к цене",
        "trend",
        warmup=8,
        params={"span": 8},
    ),
    _spec(
        "ema_12",
        "EMA(12) к цене",
        "trend",
        warmup=12,
        params={"span": 12},
    ),
    _spec(
        "ema_21",
        "EMA(21) к цене",
        "trend",
        warmup=21,
        params={"span": 21},
    ),
    _spec(
        "ema_26",
        "EMA(26) к цене",
        "trend",
        warmup=26,
        params={"span": 26},
    ),
    _spec(
        "ema_50",
        "EMA(50) к цене",
        "trend",
        warmup=50,
        params={"span": 50},
    ),
    _spec(
        "ema_stack",
        "Стек EMA(8/21/50): порядок средних",
        "trend",
        warmup=50,
        params={"fast": 8, "mid": 21, "slow": 50},
        description="1 — средние выстроены по возрастанию (тренд вверх), −1 — наоборот",
    ),
    _spec(
        "trend_slope_20",
        "Наклон лог-цены за 20 баров",
        "trend",
        warmup=21,
        params={"window": 20},
        description="Средняя лог-доходность на бар; нормируется волатильностью отдельно",
    ),
    _spec(
        "efficiency_ratio_20",
        "Коэффициент эффективности Кауфмана (20)",
        "trend",
        warmup=21,
        params={"window": 20},
        bands=(0.3, 0.6),
        description="|Δclose| / Σ|Δclose|: 1 — чистый тренд, 0 — пила",
    ),
    _spec(
        "donchian_pos_20",
        "Позиция в канале Дончиана (20) прошлых баров",
        "trend",
        warmup=21,
        params={"window": 20},
        bands=(0.2, 0.8),
        description="0 — у нижней границы, 1 — у верхней; уровни считаются по прошлым барам",
    ),
    _spec(
        "donchian_pos_55",
        "Позиция в канале Дончиана (55)",
        "trend",
        warmup=56,
        params={"window": 55},
        bands=(0.2, 0.8),
    ),
    _spec(
        "dist_high_20",
        "Расстояние до максимума 20 прошлых баров",
        "trend",
        warmup=21,
        params={"window": 20},
        description="close / max(high, 20 прошлых баров) − 1; 0 — на максимуме",
    ),
    # ---- импульс -----------------------------------------------------------
    _spec(
        "macd_pct",
        "MACD(12,26) к цене",
        "momentum",
        warmup=35,
        params={"fast": 12, "slow": 26, "signal": 9},
    ),
    _spec(
        "macd_signal_pct",
        "Сигнальная линия MACD(9) к цене",
        "momentum",
        warmup=43,
        params={"fast": 12, "slow": 26, "signal": 9},
    ),
    _spec(
        "macd_hist_pct",
        "Гистограмма MACD к цене",
        "momentum",
        warmup=43,
        params={"fast": 12, "slow": 26, "signal": 9},
        description="MACD − сигнальная линия; смена знака — смена импульса",
    ),
    _spec(
        "rsi_7",
        "RSI(7) по Уайлдеру",
        "momentum",
        warmup=8,
        params={"window": 7},
        bands=(30.0, 70.0),
    ),
    _spec(
        "rsi_14",
        "RSI(14) по Уайлдеру",
        "momentum",
        warmup=15,
        params={"window": 14},
        bands=(30.0, 70.0),
    ),
    _spec(
        "stoch_k_14_3",
        "Стохастик %K(14,3)",
        "momentum",
        warmup=16,
        params={"window": 14, "smooth": 3},
        bands=(20.0, 80.0),
    ),
    _spec(
        "stoch_d_14_3",
        "Стохастик %D(14,3)",
        "momentum",
        warmup=18,
        params={"window": 14, "smooth": 3, "d_smooth": 3},
        bands=(20.0, 80.0),
    ),
    _spec(
        "roc_10",
        "Скорость изменения (10 баров)",
        "momentum",
        warmup=11,
        params={"window": 10},
    ),
    _spec(
        "autocorr_1_20",
        "Автокорреляция доходности лага 1 (20)",
        "momentum",
        warmup=22,
        params={"window": 20},
        bands=(-0.15, 0.15),
        description=">0 — импульс продолжается, <0 — возврат к среднему",
    ),
    # ---- волатильность -----------------------------------------------------
    _spec(
        "atr_pct_14",
        "ATR(14) к цене",
        "volatility",
        warmup=15,
        params={"window": 14},
    ),
    _spec(
        "bb_pct_b_20",
        "Bollinger %B(20, 2σ)",
        "volatility",
        warmup=20,
        params={"window": 20, "width": 2.0},
        bands=(0.0, 1.0),
        description="0 — на нижней полосе, 1 — на верхней",
    ),
    _spec(
        "bb_width_20",
        "Ширина полос Боллинджера(20, 2σ)",
        "volatility",
        warmup=20,
        params={"window": 20, "width": 2.0},
        description="(верх − низ) / средняя: сжатие предшествует расширению",
    ),
    _spec(
        "bb_z_20",
        "Bollinger z-score(20)",
        "volatility",
        warmup=20,
        params={"window": 20},
        bands=(-2.0, 2.0),
    ),
    _spec(
        "keltner_pos_20",
        "Позиция в канале Кельтнера(20, 2 ATR)",
        "volatility",
        warmup=21,
        params={"window": 20, "atr_mult": 2.0},
        bands=(0.0, 1.0),
    ),
    _spec(
        "realized_vol_20",
        "Реализованная волатильность (20)",
        "volatility",
        warmup=21,
        params={"window": 20},
        description="Стандартное отклонение лог-доходности",
    ),
    _spec(
        "parkinson_vol_20",
        "Волатильность Паркинсона (20)",
        "volatility",
        warmup=20,
        params={"window": 20},
        description="Оценка по диапазону high/low, устойчивее к тонким барам",
    ),
    _spec(
        "garman_klass_vol_20",
        "Волатильность Гармана—Класса (20)",
        "volatility",
        warmup=21,
        params={"window": 20},
    ),
    _spec(
        "range_expansion_10",
        "Расширение диапазона (10)",
        "volatility",
        warmup=11,
        params={"window": 10},
        description="(high − low) текущего бара / медиана диапазона прошлых",
    ),
    _spec(
        "gap_pct",
        "Гэп к предыдущему закрытию",
        "volatility",
        warmup=1,
    ),
    # ---- объём -------------------------------------------------------------
    _spec(
        "rel_volume_20",
        "Относительный объём (20 прошлых баров)",
        "volume",
        warmup=21,
        params={"window": 20},
        description="volume / медиана объёма предыдущих 20 баров",
    ),
    _spec(
        "rel_volume_tod",
        "Относительный объём к тому же времени суток",
        "volume",
        warmup=3,
        params={"window": 20},
        description="volume / медиана объёма в этом же слоте сессии за прошлые дни (≥ 3 дней)",
    ),
    _spec(
        "vwap_dev",
        "Отклонение от сессионной VWAP",
        "volume",
        warmup=1,
        panel="oscillator",
    ),
    _spec(
        "vwap_z_20",
        "z-score отклонения от VWAP (20)",
        "volume",
        warmup=21,
        params={"window": 20},
        bands=(-2.0, 2.0),
    ),
    _spec(
        "obv_slope_20",
        "Наклон OBV (20)",
        "volume",
        warmup=21,
        params={"window": 20},
        description="Изменение накопленного объёма, нормированное средним объёмом",
    ),
    _spec(
        "cmf_20",
        "Поток денег Чакина (20)",
        "volume",
        warmup=20,
        params={"window": 20},
        bands=(-0.1, 0.1),
    ),
    _spec(
        "mfi_14",
        "Индекс потока денег MFI(14)",
        "volume",
        warmup=15,
        params={"window": 14},
        bands=(20.0, 80.0),
    ),
    _spec(
        "force_index_13",
        "Индекс силы Элдера (13)",
        "volume",
        warmup=14,
        params={"window": 13},
    ),
    # ---- оверлеи на свечи (в единицах цены) --------------------------------
    _spec(
        "ema_price_21",
        "EMA(21) — линия цены",
        "overlay",
        warmup=21,
        params={"span": 21},
        panel="overlay",
        units="price",
        description="Скользящая средняя в рублях: рисуется поверх свечей",
    ),
    _spec(
        "ema_price_50",
        "EMA(50) — линия цены",
        "overlay",
        warmup=50,
        params={"span": 50},
        panel="overlay",
        units="price",
    ),
    _spec(
        "vwap_price",
        "VWAP сессии — линия цены",
        "overlay",
        warmup=1,
        panel="overlay",
        units="price",
        description="Средневзвешенная по объёму цена текущей сессии",
    ),
    _spec(
        "bb_upper_price_20",
        "Bollinger, верхняя полоса",
        "overlay",
        warmup=20,
        params={"window": 20, "width": 2.0},
        panel="overlay",
        units="price",
    ),
    _spec(
        "bb_lower_price_20",
        "Bollinger, нижняя полоса",
        "overlay",
        warmup=20,
        params={"window": 20, "width": 2.0},
        panel="overlay",
        units="price",
    ),
    _spec(
        "donchian_high_price_20",
        "Дончиан, верхняя граница (20 прошлых)",
        "overlay",
        warmup=21,
        params={"window": 20},
        panel="overlay",
        units="price",
    ),
    _spec(
        "donchian_low_price_20",
        "Дончиан, нижняя граница (20 прошлых)",
        "overlay",
        warmup=21,
        params={"window": 20},
        panel="overlay",
        units="price",
    ),
)

INDICATOR_IDS: tuple[str, ...] = tuple(spec.indicator_id for spec in INDICATOR_CATALOG)
INDICATOR_GROUPS: tuple[str, ...] = ("trend", "momentum", "volatility", "volume", "overlay")

#: Оверлеи считаются в рублях, а не в долях цены: их единственный потребитель —
#: график, который рисует их на той же шкале, что и свечи.
OVERLAY_INDICATORS: tuple[str, ...] = tuple(
    spec.indicator_id for spec in INDICATOR_CATALOG if spec.panel == "overlay"
)

#: Нормированные индикаторы: пригодны как признаки модели.
FEATURE_INDICATORS: tuple[str, ...] = tuple(
    spec.indicator_id for spec in INDICATOR_CATALOG if spec.panel != "overlay"
)

_BY_ID: dict[str, IndicatorSpec] = {spec.indicator_id: spec for spec in INDICATOR_CATALOG}


def indicator_spec(indicator_id: str) -> IndicatorSpec:
    spec = _BY_ID.get(indicator_id)
    if spec is None:
        raise ValidationError(
            f"неизвестный индикатор: {indicator_id!r}",
            code="unknown_indicator",
            field_errors=[
                {"field": "indicators", "message": f"unknown {indicator_id}", "code": "unknown"}
            ],
        )
    return spec


def catalog_payload() -> dict[str, Any]:
    """Каталог для ``GET /api/v1/indicators`` и панели настроек терминала."""
    return {
        "impl_version": INDICATORS_IMPL_VERSION,
        "groups": [
            {
                "group": group,
                "items": [spec.to_dict() for spec in INDICATOR_CATALOG if spec.group == group],
            }
            for group in INDICATOR_GROUPS
        ],
        "total": len(INDICATOR_CATALOG),
    }


# ---------------------------------------------------------------------------
# Внутренние выражения
# ---------------------------------------------------------------------------


def _over(expr: pl.Expr) -> pl.Expr:
    return expr.over("instrument_id")


def _session_date(ts: str = "ts") -> pl.Expr:
    """Московская торговая дата бара (сессия не переходит через полночь)."""
    return pl.col(ts).dt.convert_time_zone("Europe/Moscow").dt.date()


def _true_range() -> pl.Expr:
    prev_close = _over(pl.col("close").shift(1))
    return pl.max_horizontal(
        pl.col("high") - pl.col("low"),
        (pl.col("high") - prev_close).abs(),
        (pl.col("low") - prev_close).abs(),
    )


def _atr(window: int) -> pl.Expr:
    return _over(
        _true_range().ewm_mean(alpha=1.0 / float(window), adjust=False, min_samples=window)
    )


def _ema(span: int) -> pl.Expr:
    return _over(pl.col("close").ewm_mean(span=span, adjust=False, min_samples=span))


def _safe_ratio(numerator: pl.Expr, denominator: pl.Expr) -> pl.Expr:
    """Деление, которое не притворяется числом при нулевом знаменателе."""
    return pl.when(denominator.is_finite() & (denominator > 0)).then(
        numerator / denominator
    ).otherwise(None)


def _rsi(window: int) -> pl.Expr:
    delta = _over(pl.col("close").diff())
    gain = pl.when(delta > 0).then(delta).otherwise(0.0)
    loss = pl.when(delta < 0).then(-delta).otherwise(0.0)
    alpha = 1.0 / float(window)
    avg_gain = _over(gain.ewm_mean(alpha=alpha, adjust=False, min_samples=window))
    avg_loss = _over(loss.ewm_mean(alpha=alpha, adjust=False, min_samples=window))
    rs = _safe_ratio(avg_gain, avg_loss)
    return (
        pl.when(avg_gain.is_null() | avg_loss.is_null())
        .then(None)
        .when(avg_loss == 0.0)
        .then(100.0)
        .otherwise(100.0 - 100.0 / (1.0 + rs))
    )


def _stochastic_k(window: int, smooth: int) -> pl.Expr:
    lowest = _over(pl.col("low").rolling_min(window_size=window, min_samples=window))
    highest = _over(pl.col("high").rolling_max(window_size=window, min_samples=window))
    raw = _safe_ratio(pl.col("close") - lowest, highest - lowest) * 100.0
    if smooth <= 1:
        return raw
    return _over(raw.rolling_mean(window_size=smooth, min_samples=smooth))


def _session_cumulative(expr: pl.Expr) -> pl.Expr:
    return expr.cum_sum().over(["instrument_id", _session_date()])


def _vwap() -> pl.Expr:
    # Оборот = close × volume: колонка ``value`` есть не во всех кадрах, а
    # произведение даёт ту же единицу (рубли), что и ISS.
    cum_value = _session_cumulative(pl.col("close") * pl.col("volume"))
    cum_volume = _session_cumulative(pl.col("volume"))
    return (
        pl.when(cum_volume > 0)
        .then(cum_value / cum_volume)
        .otherwise(pl.col("close"))
    )


def _obv() -> pl.Expr:
    direction = (
        pl.when(pl.col("close").diff() > 0)
        .then(1.0)
        .when(pl.col("close").diff() < 0)
        .then(-1.0)
        .otherwise(0.0)
    )
    return (direction * pl.col("volume")).cum_sum().over("instrument_id")


def _money_flow_multiplier() -> pl.Expr:
    span = pl.col("high") - pl.col("low")
    return pl.when(span > 0).then(
        ((pl.col("close") - pl.col("low")) - (pl.col("high") - pl.col("close"))) / span
    ).otherwise(0.0)


def _expression_for(indicator_id: str) -> pl.Expr:  # noqa: C901 - плоский диспетчер
    """Одна формула на индикатор; всё причинно."""

    # ---- оверлеи: значения в рублях, для графика --------------------------
    if indicator_id == "ema_price_21":
        return _ema(int(_BY_ID[indicator_id].params.get("span", 21)))
    if indicator_id == "ema_price_50":
        return _ema(int(_BY_ID[indicator_id].params.get("span", 50)))
    if indicator_id == "vwap_price":
        return _vwap()
    if indicator_id in {"bb_upper_price_20", "bb_lower_price_20"}:
        params = _BY_ID[indicator_id].params
        window = int(params["window"])
        mean = _over(pl.col("close").rolling_mean(window_size=window, min_samples=window))
        std = _over(pl.col("close").rolling_std(window_size=window, min_samples=window))
        mult = float(params.get("width", 2.0))
        return mean + mult * std if indicator_id.startswith("bb_upper") else mean - mult * std
    if indicator_id in {"donchian_high_price_20", "donchian_low_price_20"}:
        window = int(_BY_ID[indicator_id].params["window"])
        if indicator_id.startswith("donchian_high"):
            return _over(
                pl.col("high").rolling_max(window_size=window, min_samples=window).shift(1)
            )
        return _over(
            pl.col("low").rolling_min(window_size=window, min_samples=window).shift(1)
        )

    if indicator_id.startswith("ema_"):
        # Оверлей на свечи: расстояние до средней в долях цены, а не рубли.
        span = int(_BY_ID[indicator_id].params.get("span", 12))
        return _safe_ratio(_ema(span), pl.col("close")) - 1.0

    if indicator_id == "sma_20":
        window = int(_BY_ID[indicator_id].params["window"])
        sma = _over(pl.col("close").rolling_mean(window_size=window, min_samples=window))
        return sma / pl.col("close") - 1.0

    if indicator_id == "ema_stack":
        fast = _ema(int(_BY_ID[indicator_id].params["fast"]))
        mid = _ema(int(_BY_ID[indicator_id].params["mid"]))
        slow = _ema(int(_BY_ID[indicator_id].params["slow"]))
        return (
            pl.when((fast > mid) & (mid > slow))
            .then(1.0)
            .when((fast < mid) & (mid < slow))
            .then(-1.0)
            .otherwise(0.0)
        )

    if indicator_id == "trend_slope_20":
        window = int(_BY_ID[indicator_id].params["window"])
        log_close = pl.col("close").log()
        return _over(log_close - log_close.shift(window)) / float(window)

    if indicator_id == "efficiency_ratio_20":
        window = int(_BY_ID[indicator_id].params["window"])
        net = _over((pl.col("close") - pl.col("close").shift(window)).abs())
        path = _over(pl.col("close").diff().abs().rolling_sum(window_size=window, min_samples=window))
        return _safe_ratio(net, path)

    if indicator_id.startswith("donchian_pos_"):
        window = int(_BY_ID[indicator_id].params["window"])
        # Уровни — по *прошлым* барам: текущий бар не может задавать себе границу.
        highest = _over(
            pl.col("high").rolling_max(window_size=window, min_samples=window).shift(1)
        )
        lowest = _over(
            pl.col("low").rolling_min(window_size=window, min_samples=window).shift(1)
        )
        return _safe_ratio(pl.col("close") - lowest, highest - lowest)

    if indicator_id.startswith("dist_high_"):
        window = int(_BY_ID[indicator_id].params["window"])
        highest = _over(
            pl.col("high").rolling_max(window_size=window, min_samples=window).shift(1)
        )
        return _safe_ratio(pl.col("close"), highest) - 1.0

    if indicator_id in {"macd_pct", "macd_signal_pct", "macd_hist_pct"}:
        params = _BY_ID[indicator_id].params
        macd = _ema(int(params["fast"])) - _ema(int(params["slow"]))
        if indicator_id == "macd_pct":
            return macd / pl.col("close")
        signal = _over(macd.ewm_mean(span=int(params["signal"]), adjust=False,
                                     min_samples=int(params["signal"])))
        if indicator_id == "macd_signal_pct":
            return signal / pl.col("close")
        return (macd - signal) / pl.col("close")

    if indicator_id.startswith("rsi_"):
        return _rsi(int(_BY_ID[indicator_id].params["window"]))

    if indicator_id.startswith("stoch_k_"):
        params = _BY_ID[indicator_id].params
        return _stochastic_k(int(params["window"]), int(params["smooth"]))

    if indicator_id.startswith("stoch_d_"):
        params = _BY_ID[indicator_id].params
        k = _stochastic_k(int(params["window"]), int(params["smooth"]))
        d = int(params["d_smooth"])
        return _over(k.rolling_mean(window_size=d, min_samples=d))

    if indicator_id.startswith("roc_"):
        window = int(_BY_ID[indicator_id].params["window"])
        return _over(pl.col("close") / pl.col("close").shift(window) - 1.0)

    if indicator_id == "autocorr_1_20":
        window = int(_BY_ID[indicator_id].params["window"])
        ret = _over(pl.col("close").log().diff())
        lagged = ret.shift(1)
        # Корреляция Пирсона на скользящем окне, без заглядывания вперёд.
        mean_r = _over(ret.rolling_mean(window_size=window, min_samples=window))
        mean_l = _over(lagged.rolling_mean(window_size=window, min_samples=window))
        cov = _over(
            ((ret - mean_r) * (lagged - mean_l)).rolling_mean(window_size=window, min_samples=window)
        )
        std_r = _over(ret.rolling_std(window_size=window, min_samples=window))
        std_l = _over(lagged.rolling_std(window_size=window, min_samples=window))
        return _safe_ratio(cov, std_r * std_l)

    if indicator_id == "atr_pct_14":
        atr = _atr(int(_BY_ID[indicator_id].params["window"]))
        return atr / pl.col("close")

    if indicator_id in {"bb_pct_b_20", "bb_width_20", "bb_z_20"}:
        params = _BY_ID[indicator_id].params
        window = int(params["window"])
        mean = _over(pl.col("close").rolling_mean(window_size=window, min_samples=window))
        std = _over(pl.col("close").rolling_std(window_size=window, min_samples=window))
        if indicator_id == "bb_z_20":
            return _safe_ratio(pl.col("close") - mean, std)
        width_mult = float(params.get("width", 2.0))
        if indicator_id == "bb_width_20":
            return _safe_ratio(std * 2.0 * width_mult, mean)
        lower = mean - width_mult * std
        upper = mean + width_mult * std
        return _safe_ratio(pl.col("close") - lower, upper - lower)

    if indicator_id == "keltner_pos_20":
        params = _BY_ID[indicator_id].params
        window = int(params["window"])
        atr = _atr(window)
        mid = _over(pl.col("close").rolling_mean(window_size=window, min_samples=window))
        mult = float(params.get("atr_mult", 2.0))
        return _safe_ratio(pl.col("close") - (mid - mult * atr), 2.0 * mult * atr)

    if indicator_id == "realized_vol_20":
        window = int(_BY_ID[indicator_id].params["window"])
        return _over(pl.col("close").log().diff().rolling_std(window_size=window, min_samples=window))

    if indicator_id == "parkinson_vol_20":
        window = int(_BY_ID[indicator_id].params["window"])
        term = _over((pl.col("high") / pl.col("low")).log().pow(2))
        mean_term = _over(term.rolling_mean(window_size=window, min_samples=window))
        return (mean_term / (4.0 * 0.6931471805599453)).sqrt()

    if indicator_id == "garman_klass_vol_20":
        window = int(_BY_ID[indicator_id].params["window"])
        hl = (pl.col("high") / pl.col("low")).log().pow(2)
        co = (pl.col("close") / pl.col("open")).log().pow(2)
        term = _over(0.5 * hl - (2.0 * 0.6931471805599453 - 1.0) * co)
        mean_term = _over(term.rolling_mean(window_size=window, min_samples=window))
        return pl.when(mean_term >= 0).then(mean_term.sqrt()).otherwise(None)

    if indicator_id == "range_expansion_10":
        window = int(_BY_ID[indicator_id].params["window"])
        span = pl.col("high") - pl.col("low")
        baseline = _over(span.shift(1).rolling_median(window_size=window, min_samples=window))
        return _safe_ratio(span, baseline)

    if indicator_id == "gap_pct":
        prev_close = _over(pl.col("close").shift(1))
        return _safe_ratio(pl.col("open"), prev_close) - 1.0

    if indicator_id == "rel_volume_20":
        window = int(_BY_ID[indicator_id].params["window"])
        baseline = _over(pl.col("volume").shift(1).rolling_median(window_size=window, min_samples=window))
        return _safe_ratio(pl.col("volume"), baseline)

    if indicator_id == "rel_volume_tod":
        window = int(_BY_ID[indicator_id].params["window"])
        slot = pl.col("ts").dt.convert_time_zone("Europe/Moscow").dt.time()
        # Один бар в слоте за сессию: окно из 20 наблюдений — это 20 прошлых дней.
        # ``min_samples=3`` даёт индикатору заработать на короткой истории, но
        # тогда он помечен в описании как «не менее 3 прошлых дней».
        baseline = (
            pl.col("volume")
            .shift(1)
            .rolling_median(window_size=window, min_samples=3)
            .over(["instrument_id", slot])
        )
        return _safe_ratio(pl.col("volume"), baseline)

    if indicator_id == "vwap_dev":
        return _safe_ratio(pl.col("close"), _vwap()) - 1.0

    if indicator_id == "vwap_z_20":
        window = int(_BY_ID[indicator_id].params["window"])
        dev = _safe_ratio(pl.col("close"), _vwap()) - 1.0
        mean = _over(dev.rolling_mean(window_size=window, min_samples=window))
        std = _over(dev.rolling_std(window_size=window, min_samples=window))
        return _safe_ratio(dev - mean, std)

    if indicator_id == "obv_slope_20":
        window = int(_BY_ID[indicator_id].params["window"])
        obv = _obv()
        change = obv - obv.shift(window)
        avg_volume = _over(pl.col("volume").rolling_mean(window_size=window, min_samples=window))
        return _safe_ratio(change, avg_volume * float(window))

    if indicator_id == "cmf_20":
        window = int(_BY_ID[indicator_id].params["window"])
        flow = (pl.col("volume") * _money_flow_multiplier())
        num = _over(flow.rolling_sum(window_size=window, min_samples=window))
        den = _over(pl.col("volume").rolling_sum(window_size=window, min_samples=window))
        return _safe_ratio(num, den)

    if indicator_id == "mfi_14":
        window = int(_BY_ID[indicator_id].params["window"])
        typical = (pl.col("high") + pl.col("low") + pl.col("close")) / 3.0
        raw_flow = typical * pl.col("volume")
        up = pl.when(typical > typical.shift(1)).then(raw_flow).otherwise(0.0)
        down = pl.when(typical < typical.shift(1)).then(raw_flow).otherwise(0.0)
        pos = _over(up.rolling_sum(window_size=window, min_samples=window))
        neg = _over(down.rolling_sum(window_size=window, min_samples=window))
        ratio = _safe_ratio(pos, neg)
        return (
            pl.when(pos.is_null() | neg.is_null())
            .then(None)
            .when(neg == 0.0)
            .then(100.0)
            .otherwise(100.0 - 100.0 / (1.0 + ratio))
        )

    if indicator_id == "force_index_13":
        window = int(_BY_ID[indicator_id].params["window"])
        raw = pl.col("close").diff() * pl.col("volume")
        mean = _over(raw.rolling_mean(window_size=window, min_samples=window))
        avg_volume = _over(pl.col("volume").rolling_mean(window_size=window, min_samples=window))
        return _safe_ratio(mean, avg_volume * pl.col("close"))

    raise ValidationError(
        f"нет реализации для индикатора {indicator_id!r}",
        code="indicator_not_implemented",
        field_errors=[
            {"field": "indicators", "message": indicator_id, "code": "not_implemented"}
        ],
    )


def indicator_expressions(indicator_ids: Iterable[str]) -> list[pl.Expr]:
    """Выражения для набора индикаторов, с именами колонок по id."""
    expressions: list[pl.Expr] = []
    for indicator_id in indicator_ids:
        indicator_spec(indicator_id)
        expressions.append(_expression_for(indicator_id).alias(indicator_id))
    return expressions


def compute_indicators(
    frame: pl.DataFrame,
    indicator_ids: Iterable[str],
    *,
    keep_context: bool = True,
) -> pl.DataFrame:
    """Добавить индикаторы к кадру баров.

    Кадр должен содержать ``ts, open, high, low, close, volume`` и быть отсортирован
    по ``(instrument_id, ts)``. Nestonesивые строки прогрева остаются ``null``:
    отсечение делает вызывающий код, чтобы не терять строки чужой истории.
    """
    ids = list(dict.fromkeys(indicator_ids))
    if not ids:
        return frame
    missing = [column for column in REQUIRED_BAR_COLUMNS if column not in frame.columns]
    if missing:
        raise ValidationError(
            f"в кадре баров нет колонок: {', '.join(missing)}",
            code="missing_bar_columns",
            field_errors=[
                {"field": name, "message": "missing", "code": "missing"} for name in missing
            ],
        )
    out = frame.sort(["instrument_id", "ts"]) if "instrument_id" in frame.columns else frame.sort("ts")
    if "instrument_id" not in out.columns:
        # Один инструмент без явного идентификатора (терминал, ручная проверка):
        # даём константу, чтобы оконные функции работали по тому же контракту.
        out = out.with_columns(pl.lit("_single").alias("instrument_id"))
        drop_id = True
    else:
        drop_id = False
    out = out.with_columns(indicator_expressions(ids))
    if drop_id:
        out = out.drop("instrument_id")
    if not keep_context:
        keep = ["ts", "instrument_id", *ids]
        out = out.select([column for column in keep if column in out.columns])
    return out


def warmup_of(indicator_ids: Iterable[str]) -> int:
    """Сколько ведущих баров нужно, чтобы все индикаторы набора были готовы."""
    return max((indicator_spec(item).warmup for item in indicator_ids), default=0)


__all__ = [
    "FEATURE_INDICATORS",
    "INDICATOR_CATALOG",
    "INDICATOR_GROUPS",
    "INDICATOR_IDS",
    "INDICATORS_IMPL_VERSION",
    "IndicatorSpec",
    "OVERLAY_INDICATORS",
    "REQUIRED_BAR_COLUMNS",
    "catalog_payload",
    "compute_indicators",
    "indicator_expressions",
    "indicator_spec",
    "warmup_of",
]
