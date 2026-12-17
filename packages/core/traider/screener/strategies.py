"""Trading strategies evaluated on causal signals.

Execution contract (spec §5 — this is what makes screener numbers honest):

* a signal is computed from bar ``t`` only;
* the trade is executed on the **next** available quote, i.e. the open of bar
  ``t+1``. The signal bar's own high/low is *never* an entry price and never
  decides whether a stop or a take was reached;
* costs are explicit: commission and slippage in basis points, applied on entry
  and on exit, so ``net_return`` is below ``gross_return``;
* a liquidity cap limits the position to ``max_participation`` of the executed
  bar's volume; when that (or the capital) yields less than one lot, the trade is
  **not taken** — a zero-size fill would silently distort expectancy;
* when one bar contains both the stop and the take level, the **stop is assumed
  to have been hit first** — the conservative branch;
* when no usable price exists on the execution bar, no trade happens.

The rule set is pre-declared and small on purpose: the screener ranks
*instruments* against fixed rules, it does not search for a rule that happens to
look good on the test period.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal, Sequence

import polars as pl

from .factors import FactorParams, compute_factors

StrategyName = Literal[
    "breakout",
    "momentum",
    "mean_reversion",
    "vwap_reversion",
    "orb",
    "vwap_reclaim",
    "momentum_ignition",
    "pullback_trend",
    "squeeze_expansion",
]

STRATEGY_NAMES: tuple[str, ...] = (
    "breakout",
    "momentum",
    "mean_reversion",
    "vwap_reversion",
    "orb",
    "vwap_reclaim",
    "momentum_ignition",
    "pullback_trend",
    "squeeze_expansion",
)

#: Правила, которым нужен набор индикаторов (а не только базовые факторы).
INDICATOR_STRATEGIES: tuple[str, ...] = (
    "orb",
    "vwap_reclaim",
    "momentum_ignition",
    "pullback_trend",
    "squeeze_expansion",
)

Side = Literal["long", "short"]

#: Why a position was closed.
ExitReason = Literal["stop", "take", "time", "end_of_data", "session_close"]

NO_SIGNAL = 0
LONG = 1
SHORT = -1


@dataclass(frozen=True, slots=True)
class StrategyParams:
    """Costs, risk multiples and signal thresholds shared by all strategies.

    Costs are **per side**. A long pays the buy rate on entry and the sell rate
    on exit, so a scenario with 0 % purchase and 0.03 % sale is charged 3 bps for
    the round trip, not 6. ``commission_bps``/``slippage_bps`` remain as the
    symmetric shorthand (legacy payloads and tests), and the ``fee_profile_*``
    fields record which scenario was actually used so a report can name it.
    """

    commission_bps: float = 5.0
    slippage_bps: float = 2.0
    max_participation: float = 0.05
    stop_atr_mult: float = 1.5
    take_atr_mult: float = 3.0
    lot_size: int = 1
    capital: float = 100_000.0
    capital_fraction: float = 1.0
    allow_short: bool = False
    breakout_buffer_bps: float = 0.0
    momentum_min_roc: float = 0.001
    zscore_threshold: float = 1.5
    vwap_dev_threshold: float = 0.002
    atr_pct_max: float = 0.05
    min_ready_bars: int = 25
    #: Подтверждения для новых правил (все — причинные величины бара t).
    min_relative_volume: float = 1.0
    min_efficiency_ratio: float = 0.0
    min_bb_pct_b: float = 0.0
    max_bb_width: float = 1.0
    min_channel_position: float = 0.0
    rsi_long_max: float = 100.0
    rsi_short_min: float = 0.0
    #: Утренний диапазон ORB: сколько баров от начала сессии считаются «открытием».
    opening_range_bars: int = 3
    #: Запрет входа в конце сессии: не позже N минут до закрытия.
    session_close_buffer_min: int = 0
    #: Не переносить позицию через ночь: выход не позже последнего бара сессии,
    #: в которой был вход. Внутридневной режим включает это принудительно.
    force_session_close: bool = False
    #: Independent per-side rates. ``None`` means "use the symmetric shorthand".
    commission_buy_bps: float | None = None
    commission_sell_bps: float | None = None
    slippage_buy_bps: float | None = None
    slippage_sell_bps: float | None = None
    #: Identity of the scenario, so the run report can name it instead of a bare number.
    fee_profile_id: str = ""
    fee_profile_version: int = 0
    fee_profile_status: str = ""

    def __post_init__(self) -> None:
        for name in (
            "commission_bps",
            "slippage_bps",
            "commission_buy_bps",
            "commission_sell_bps",
            "slippage_buy_bps",
            "slippage_sell_bps",
        ):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError("costs must not be negative")
        if not 0 < self.max_participation <= 1:
            raise ValueError("max_participation must be in (0, 1]")
        if self.stop_atr_mult <= 0 or self.take_atr_mult <= 0:
            raise ValueError("stop/take multiples must be positive")
        if self.lot_size < 1:
            raise ValueError("lot_size must be >= 1")
        if self.capital <= 0:
            raise ValueError("capital must be positive")
        if not 0 < self.capital_fraction <= 1:
            raise ValueError("capital_fraction must be in (0, 1]")

    @property
    def buy_rate_bps(self) -> float:
        """Broker rate plus slippage paid when buying."""
        commission = (
            self.commission_bps if self.commission_buy_bps is None else self.commission_buy_bps
        )
        slippage = self.slippage_bps if self.slippage_buy_bps is None else self.slippage_buy_bps
        return float(commission) + float(slippage)

    @property
    def sell_rate_bps(self) -> float:
        """Broker rate plus slippage paid when selling."""
        commission = (
            self.commission_bps if self.commission_sell_bps is None else self.commission_sell_bps
        )
        slippage = self.slippage_bps if self.slippage_sell_bps is None else self.slippage_sell_bps
        return float(commission) + float(slippage)

    @property
    def round_trip_cost_bps(self) -> float:
        """Long round trip: buy on entry, sell on exit."""
        return self.buy_rate_bps + self.sell_rate_bps

    @property
    def cost_rate(self) -> float:
        """Round-trip cost as a fraction of notional."""
        return self.round_trip_cost_bps / 10_000.0


@dataclass(frozen=True, slots=True)
class Trade:
    """One completed round trip produced by a strategy."""

    instrument_id: str
    strategy: str
    side: str
    signal_ts: str
    entry_ts: str
    exit_ts: str
    entry_price: float
    exit_price: float
    stop_price: float
    take_price: float
    quantity: int
    bars_held: int
    gross_return: float
    net_return: float
    exit_reason: str
    participation: float
    notional: float
    #: Отклонение сигнального индикатора на баре решения: по нему отчёт строит
    #: срез «сила сигнала × результат». Ноль означает «сила не рассчитана»,
    #: а не «сигнал слабый».
    signal_strength: float = 0.0


def strategy_params_for_preset(
    preset: str,
    *,
    lot_size: int = 1,
    capital: float = 100_000.0,
    fee_profile: Any = None,
    intraday: bool = False,
) -> StrategyParams:
    """Preset-level risk/liquidity profile and the **shared** cost scenario.

    A preset changes *risk and thresholds*, never the tariff: the audit found the
    preset silently setting its own ``commission_bps``/``slippage_bps`` (5/4 in
    «волатильный», 4/1 in «ликвидный»), so two runs with the same fee profile
    produced different net numbers. Costs now come from one versioned
    :class:`traider.research.fees.FeeProfile`; without one the module default is
    used and clearly labelled as a scenario, not a tariff.

    ``intraday=True`` — профиль для внутридневных сделок (удержание до 6 часов):
    короче стоп, ниже участие в объёме, строже фильтр волатильности, потому что
    третий эшелон на часовых барах даёт мало ликвидности.
    """
    from ..research import fees as FEES

    profile = fee_profile or FEES.profile_from_payload(None)
    cost_fields = {
        "commission_buy_bps": float(profile.buy_bps),
        "commission_sell_bps": float(profile.sell_bps),
        "slippage_buy_bps": float(profile.slippage_buy_bps),
        "slippage_sell_bps": float(profile.slippage_sell_bps),
        # The symmetric fields mirror the buy side so legacy readers of
        # ``commission_bps`` do not disagree with the per-side arithmetic.
        "commission_bps": float(profile.buy_bps),
        "slippage_bps": float(profile.slippage_buy_bps),
        "fee_profile_id": profile.profile_id,
        "fee_profile_version": int(profile.version),
        "fee_profile_status": profile.status,
    }
    normalized = (preset or "balanced").strip().lower()
    if normalized in {"scalp", "intraday_scalp", "скальп"}:
        return StrategyParams(
            **cost_fields,
            max_participation=0.005,
            stop_atr_mult=1.0,
            take_atr_mult=1.6,
            lot_size=lot_size,
            capital=capital,
            atr_pct_max=0.04,
            min_relative_volume=1.3,
            min_ready_bars=40,
            opening_range_bars=2,
            session_close_buffer_min=20,
        )
    if normalized in {"intraday", "внутридневной"} or intraday:
        return StrategyParams(
            **cost_fields,
            max_participation=0.01,
            stop_atr_mult=1.2,
            take_atr_mult=2.2,
            lot_size=lot_size,
            capital=capital,
            atr_pct_max=0.06,
            min_relative_volume=1.1,
            min_ready_bars=30,
        )
    if normalized in {"volatile", "high_volatility", "волатильный"}:
        return StrategyParams(
            **cost_fields,
            max_participation=0.03,
            stop_atr_mult=2.0,
            take_atr_mult=4.0,
            lot_size=lot_size,
            capital=capital,
            zscore_threshold=2.0,
            atr_pct_max=0.08,
        )
    if normalized in {"liquid", "ликвидный"}:
        return StrategyParams(
            **cost_fields,
            max_participation=0.08,
            stop_atr_mult=1.5,
            take_atr_mult=2.5,
            lot_size=lot_size,
            capital=capital,
            momentum_min_roc=0.0005,
            atr_pct_max=0.03,
        )
    return StrategyParams(**cost_fields, lot_size=lot_size, capital=capital)


def compute_signal(
    frame: pl.DataFrame,
    strategy: StrategyName,
    params: StrategyParams | None = None,
    *,
    factor_params: FactorParams | None = None,
) -> pl.DataFrame:
    """Append a ``signal`` column (1 long, -1 short, 0 none) to a factor frame.

    Factors are computed on the fly when absent, so a caller can never
    accidentally evaluate a raw price column as if it were a factor.
    """
    cfg = params or StrategyParams()
    needs_indicators = strategy in INDICATOR_STRATEGIES
    if "range_high_prev" not in frame.columns or (
        needs_indicators and "efficiency_ratio_20" not in frame.columns
    ):
        frame = compute_factors(frame, factor_params or FactorParams(include_indicators=True))
    # Новым правилам нужны индикаторы; если кадр пришёл без них, считаем на месте.
    required_columns = {
        "orb": ("ema_21", "atr_pct_14", "rel_volume_20"),
        "vwap_reclaim": ("vwap_dev", "rsi_14", "rel_volume_20"),
        "momentum_ignition": ("rel_volume_tod", "ema_stack", "atr_pct_14"),
        "pullback_trend": ("ema_21", "ema_50", "rsi_14"),
        "squeeze_expansion": ("bb_width_20", "range_expansion_10", "atr_pct_14"),
    }.get(strategy, ())
    if required_columns and any(column not in frame.columns for column in required_columns):
        from ..indicators import compute_indicators

        frame = compute_indicators(frame, required_columns)

    if strategy == "breakout":
        buffer = cfg.breakout_buffer_bps / 10_000.0
        long_condition = pl.col("close") > pl.col("range_high_prev") * (1.0 + buffer)
        short_condition = pl.col("close") < pl.col("range_low_prev") * (1.0 - buffer)
    elif strategy == "momentum":
        long_condition = (pl.col("roc_n") >= cfg.momentum_min_roc) & (pl.col("log_ret_1") > 0)
        short_condition = (pl.col("roc_n") <= -cfg.momentum_min_roc) & (pl.col("log_ret_1") < 0)
    elif strategy == "mean_reversion":
        long_condition = (pl.col("zscore_sma") <= -cfg.zscore_threshold) & (
            pl.col("atr_pct") <= cfg.atr_pct_max
        )
        short_condition = (pl.col("zscore_sma") >= cfg.zscore_threshold) & (
            pl.col("atr_pct") <= cfg.atr_pct_max
        )
    elif strategy == "vwap_reversion":
        long_condition = pl.col("vwap_dev") <= -cfg.vwap_dev_threshold
        short_condition = pl.col("vwap_dev") >= cfg.vwap_dev_threshold
    elif strategy == "orb":
        # Opening range breakout: границы = экстремумы первых N баров сессии,
        # доступные только внутри той же сессии (окно считается по прошлому).
        session = pl.col("ts").dt.convert_time_zone("Europe/Moscow").dt.date()
        bars_in_session = pl.int_range(0, pl.len()).over([session])
        opening = bars_in_session < cfg.opening_range_bars
        or_high = pl.col("high").filter(opening).max().over([session])
        or_low = pl.col("low").filter(opening).min().over([session])
        # Вход разрешён только после формирования диапазона.
        after_or = bars_in_session >= cfg.opening_range_bars
        buffer = cfg.breakout_buffer_bps / 10_000.0
        confirm = pl.col("rel_volume_20") >= cfg.min_relative_volume
        long_condition = (
            after_or
            & (pl.col("close") > or_high * (1.0 + buffer))
            & confirm
            & (pl.col("efficiency_ratio_20") >= cfg.min_efficiency_ratio)
        )
        short_condition = (
            after_or
            & (pl.col("close") < or_low * (1.0 - buffer))
            & confirm
            & (pl.col("efficiency_ratio_20") >= cfg.min_efficiency_ratio)
        )
    elif strategy == "vwap_reclaim":
        # Возврат к VWAP: цена была ниже, восстановилась выше, RSI не перегрет.
        below = pl.col("vwap_dev") < -cfg.vwap_dev_threshold
        was_below = below.shift(1).fill_null(False)
        long_condition = (
            was_below
            & (pl.col("vwap_dev") >= 0.0)
            & (pl.col("rsi_14") <= cfg.rsi_long_max)
            & (pl.col("rel_volume_20") >= cfg.min_relative_volume)
        )
        above = pl.col("vwap_dev") > cfg.vwap_dev_threshold
        was_above = above.shift(1).fill_null(False)
        short_condition = (
            was_above
            & (pl.col("vwap_dev") <= 0.0)
            & (pl.col("rsi_14") >= cfg.rsi_short_min)
            & (pl.col("rel_volume_20") >= cfg.min_relative_volume)
        )
    elif strategy == "momentum_ignition":
        # Импульс с объёмным поджигом: средние по порядку, объём к тому же времени.
        long_condition = (
            (pl.col("ema_stack") > 0)
            & (pl.col("rel_volume_tod") >= cfg.min_relative_volume)
            & (pl.col("atr_pct_14") <= cfg.atr_pct_max)
            & (pl.col("stoch_k_14_3") < 80.0)
        )
        short_condition = (
            (pl.col("ema_stack") < 0)
            & (pl.col("rel_volume_tod") >= cfg.min_relative_volume)
            & (pl.col("atr_pct_14") <= cfg.atr_pct_max)
            & (pl.col("stoch_k_14_3") > 20.0)
        )
    elif strategy == "pullback_trend":
        # Откат к EMA(21) внутри тренда: цена выше EMA(50), а закрытие коснулось
        # средней. Порог 0.5% — «рядом с линией», иначе сигналом считается любой
        # тренд целиком.
        long_condition = (
            (pl.col("close") > pl.col("ema_50"))
            & (pl.col("close") <= pl.col("ema_21") * 1.005)
            & (pl.col("rsi_14") < 60.0)
            & (pl.col("rsi_14") > 30.0)
        )
        short_condition = (
            (pl.col("close") < pl.col("ema_50"))
            & (pl.col("close") >= pl.col("ema_21") * 0.995)
            & (pl.col("rsi_14") > 40.0)
            & (pl.col("rsi_14") < 70.0)
        )
    elif strategy == "squeeze_expansion":
        # Сжатие полос, затем расширение диапазона: вход по направлению бара.
        squeeze = pl.col("bb_width_20") <= cfg.max_bb_width
        expansion = pl.col("range_expansion_10") >= cfg.min_relative_volume
        long_condition = (
            squeeze
            & expansion
            & (pl.col("log_ret_1") > 0)
            & (pl.col("atr_pct_14") <= cfg.atr_pct_max)
        )
        short_condition = (
            squeeze
            & expansion
            & (pl.col("log_ret_1") < 0)
            & (pl.col("atr_pct_14") <= cfg.atr_pct_max)
        )
    else:
        raise ValueError(f"unknown strategy {strategy!r}; expected one of {STRATEGY_NAMES}")

    # Factors are only meaningful after the longest warm-up window; a minimum bar
    # count keeps the first rows from producing accidental signals.
    ready = (
        pl.col("atr_n").is_not_null()
        & pl.col("atr_n").is_finite()
        & (pl.col("atr_n") > 0)
        & (pl.int_range(0, pl.len()) >= cfg.min_ready_bars)
    )

    signal = (
        pl.when(long_condition)
        .then(pl.lit(LONG, dtype=pl.Int8))
        .when(short_condition)
        .then(pl.lit(SHORT, dtype=pl.Int8))
        .otherwise(pl.lit(NO_SIGNAL, dtype=pl.Int8))
        .alias("signal")
    )
    enriched = frame.with_columns(signal)
    if not cfg.allow_short:
        enriched = enriched.with_columns(
            pl.when(pl.col("signal") == SHORT)
            .then(pl.lit(NO_SIGNAL, dtype=pl.Int8))
            .otherwise(pl.col("signal"))
            .alias("signal")
        )
    return enriched.with_columns(
        pl.when(ready)
        .then(pl.col("signal"))
        .otherwise(pl.lit(NO_SIGNAL, dtype=pl.Int8))
        .alias("signal"),
        # Сила сигнала в единицах своего индикатора: у пробоя — насколько цена
        # ушла за границу в ATR, у возврата — насколько глубоко ушла z-score.
        # Отчёт делит сделки по этому столбцу, чтобы ответить на вопрос «работает
        # ли сильный сигнал лучше слабого», а не только «работает ли правило».
        _signal_strength_expression(strategy, cfg).alias("signal_strength"),
    )


def _signal_strength_expression(strategy: str, cfg: StrategyParams) -> pl.Expr:
    """Безразмерная сила сигнала на баре решения (0 при отсутствии сигнала)."""
    if strategy == "breakout":
        atr = pl.col("atr_n")
        return (
            pl.when(pl.col("close") > pl.col("range_high_prev"))
            .then((pl.col("close") - pl.col("range_high_prev")) / atr)
            .when(pl.col("close") < pl.col("range_low_prev"))
            .then((pl.col("range_low_prev") - pl.col("close")) / atr)
            .otherwise(0.0)
        )
    if strategy == "momentum":
        return pl.col("roc_n").abs() / max(cfg.momentum_min_roc, 1e-9)
    if strategy == "mean_reversion":
        return pl.col("zscore_sma").abs() / max(cfg.zscore_threshold, 1e-9)
    if strategy == "vwap_reversion":
        return pl.col("vwap_dev").abs() / max(cfg.vwap_dev_threshold, 1e-9)
    if strategy == "orb":
        return (pl.col("efficiency_ratio_20") * pl.col("rel_volume_20")).fill_null(0.0)
    if strategy == "vwap_reclaim":
        return (pl.col("vwap_dev").abs() / max(cfg.vwap_dev_threshold, 1e-9)) * pl.col(
            "rel_volume_20"
        ).fill_null(1.0)
    if strategy == "momentum_ignition":
        return pl.col("rel_volume_tod").fill_null(1.0) * pl.col("atr_pct_14").is_not_null().cast(
            pl.Float64
        )
    if strategy == "pullback_trend":
        return (pl.col("rsi_14") - 50.0).abs() / 50.0
    if strategy == "squeeze_expansion":
        return pl.col("range_expansion_10").fill_null(0.0)
    return pl.lit(0.0)


def prepare_signal_series(enriched: pl.DataFrame) -> dict[str, list[object]]:
    """Convert a signal-enriched frame to Python lists once per strategy.

    The simulation loop is pure Python; converting the columns once and reusing
    the lists across horizons avoids repeating the work for every horizon.
    """
    return {
        "signal": [int(value or 0) for value in enriched.get_column("signal").to_list()],
        "ts": enriched.get_column("ts").to_list(),
        "open": enriched.get_column("open").to_list(),
        "high": enriched.get_column("high").to_list(),
        "low": enriched.get_column("low").to_list(),
        "close": enriched.get_column("close").to_list(),
        "volume": enriched.get_column("volume").to_list(),
        "atr": enriched.get_column("atr_n").to_list(),
        "strength": (
            [
                float(value) if value is not None else 0.0
                for value in enriched.get_column("signal_strength").to_list()
            ]
            if "signal_strength" in enriched.columns
            else [0.0] * enriched.height
        ),
        # Номер сессии (московская дата) — по нему обрезается удержание, чтобы
        # внутридневная сделка не переносилась через ночь.
        "session": _session_ordinals(enriched.get_column("ts").to_list()),
    }


def _session_ordinals(timestamps: Sequence[object]) -> list[int]:
    """Ordinal number of the Moscow trading date for every bar."""
    from ..timeutil import from_iso

    ordinals: list[int] = []
    seen: dict[str, int] = {}
    for value in timestamps:
        text = _iso(value)
        day = text[:10]
        if day not in seen:
            seen[day] = len(seen)
        ordinals.append(seen[day])
    _ = from_iso  # документирует, что ключ — ISO-дата, а не локальное время
    return ordinals


def simulate_from_series(
    series: dict[str, list[object]],
    strategy: StrategyName,
    horizon_min: int,
    params: StrategyParams | None = None,
    *,
    interval_min: int,
    instrument_id: str = "",
) -> list[Trade]:
    """Forward pass over pre-prepared series (signal on ``t``, execution ``t+1``)."""
    cfg = params or StrategyParams()
    if horizon_min <= 0:
        raise ValueError("horizon_min must be positive")
    if len(series["signal"]) < cfg.min_ready_bars + 2:
        return []

    step_minutes = max(1, int(interval_min))
    bars_ahead = max(1, int(math.ceil(horizon_min / step_minutes)))

    signals = series["signal"]
    trades: list[Trade] = []
    index = 0
    total = len(signals)
    while index < total - 1:
        signal = signals[index]
        if signal == NO_SIGNAL:
            index += 1
            continue
        outcome = _round_trip(
            signal=signal,
            signal_index=index,
            bars_ahead=bars_ahead,
            cfg=cfg,
            series=series,
            instrument_id=instrument_id,
            strategy=strategy,
        )
        if outcome is None:
            index += 1
            continue
        trade, exit_index = outcome
        trades.append(trade)
        index = exit_index + 1
    return trades


def simulate_strategy(
    frame: pl.DataFrame,
    strategy: StrategyName,
    horizon_min: int,
    params: StrategyParams | None = None,
    *,
    interval_min: int | None = None,
    instrument_id: str = "",
    factor_params: FactorParams | None = None,
) -> list[Trade]:
    """One forward pass: signal on ``t``, execution on ``t+1``, management after.

    ``frame`` must be sorted by ``ts`` and describe a single instrument.
    Positions do not overlap: while a trade is open, further signals are ignored.
    """
    cfg = params or StrategyParams()
    if horizon_min <= 0:
        raise ValueError("horizon_min must be positive")
    if frame.height < cfg.min_ready_bars + 2:
        return []

    enriched = compute_signal(frame, strategy, cfg, factor_params=factor_params)
    step_minutes = int(interval_min or _infer_interval_minutes(enriched))
    series = prepare_signal_series(enriched)
    return simulate_from_series(
        series,
        strategy,
        horizon_min,
        cfg,
        interval_min=step_minutes,
        instrument_id=instrument_id,
    )


def strategy_trade_summary(trades: list[Trade]) -> dict[str, float]:
    """Arithmetic summary of a trade list (full metrics live in the engine)."""
    if not trades:
        return {
            "trade_count": 0.0,
            "net_expectancy": 0.0,
            "median_net_return": 0.0,
            "win_rate": 0.0,
            "turnover": 0.0,
        }
    returns = sorted(trade.net_return for trade in trades)
    count = len(returns)
    median = (
        returns[count // 2] if count % 2 else 0.5 * (returns[count // 2 - 1] + returns[count // 2])
    )
    return {
        "trade_count": float(count),
        "net_expectancy": sum(returns) / count,
        "median_net_return": median,
        "win_rate": sum(1 for value in returns if value > 0) / count,
        "turnover": sum(trade.notional for trade in trades),
    }


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _round_trip(
    *,
    signal: int,
    signal_index: int,
    bars_ahead: int,
    cfg: StrategyParams,
    series: dict[str, list[object]],
    instrument_id: str,
    strategy: str,
) -> tuple[Trade, int] | None:
    """Build one trade or return ``None`` when the signal is not executable."""
    atr = _as_float(series["atr"][signal_index])
    if not math.isfinite(atr) or atr <= 0:
        return None

    entry_index = signal_index + 1
    if entry_index >= len(series["open"]):
        return None
    # Execution price: the *next* bar's open. The signal bar's high/low is not
    # read anywhere in this function, which is what makes the test verifiable.
    raw_entry = _as_float(series["open"][entry_index])
    if raw_entry <= 0:
        return None

    side: Side = "long" if signal == LONG else "short"
    # Slippage is a *separate debit* from the reference price, exactly like the
    # reference fee model: no execution price ever carries the deviation, and
    # ``cost_rate`` charges it once per side. Adding it to the price and again to
    # the round trip showed about -6 bps for a 2 bps per side scenario (P06).
    entry_price = raw_entry

    if side == "long":
        stop_price = entry_price - cfg.stop_atr_mult * atr
        take_price = entry_price + cfg.take_atr_mult * atr
    else:
        stop_price = entry_price + cfg.stop_atr_mult * atr
        take_price = entry_price - cfg.take_atr_mult * atr
    if stop_price <= 0 or take_price <= 0:
        return None

    volume = _as_float(series["volume"][entry_index])
    quantity = _position_size(price=entry_price, volume=volume, params=cfg)
    if quantity <= 0:
        return None

    exit_index, exit_price, exit_reason = _resolve_exit(
        entry_index=entry_index,
        bars_ahead=bars_ahead,
        side=side,
        stop_price=stop_price,
        take_price=take_price,
        highs=series["high"],
        lows=series["low"],
        closes=series["close"],
        sessions=series.get("session"),
        force_session_close=cfg.force_session_close,
    )
    if exit_reason == "end_of_data" and _as_float(series["close"][exit_index]) <= 0:
        return None

    if side == "long":
        gross = exit_price / entry_price - 1.0
    else:
        gross = 1.0 - exit_price / entry_price
    net = gross - cfg.cost_rate

    trade = Trade(
        instrument_id=instrument_id,
        strategy=strategy,
        side=side,
        signal_ts=_iso(series["ts"][signal_index]),
        entry_ts=_iso(series["ts"][entry_index]),
        exit_ts=_iso(series["ts"][exit_index]),
        entry_price=entry_price,
        exit_price=exit_price,
        stop_price=stop_price,
        take_price=take_price,
        quantity=quantity,
        bars_held=exit_index - signal_index,
        gross_return=gross,
        net_return=net,
        exit_reason=exit_reason,
        participation=(quantity / volume) if volume > 0 else 1.0,
        notional=entry_price * quantity,
        signal_strength=(
            float(series["strength"][signal_index])
            if series.get("strength") and signal_index < len(series["strength"])
            else 0.0
        ),
    )
    return trade, exit_index


def _resolve_exit(
    *,
    entry_index: int,
    bars_ahead: int,
    side: str,
    stop_price: float,
    take_price: float,
    highs: list[object],
    lows: list[object],
    closes: list[object],
    sessions: list[int] | None = None,
    force_session_close: bool = False,
) -> tuple[int, float, str]:
    """Walk bars forward; a stop wins over a take inside the same bar.

    ``force_session_close`` обрезает удержание последним баром сессии входа: без
    этого «внутридневная» сделка тихо ночевала бы, а отчёт показывал бы удержание
    в минутах, которых в сессии не было.
    """
    last_index = len(closes) - 1
    deadline = min(entry_index + bars_ahead, last_index)
    if force_session_close and sessions:
        entry_session = sessions[entry_index]
        session_end = entry_index
        while session_end + 1 <= last_index and sessions[session_end + 1] == entry_session:
            session_end += 1
        deadline = min(deadline, session_end)
    for index in range(entry_index, deadline + 1):
        high = _as_float(highs[index])
        low = _as_float(lows[index])
        if high <= 0 or low <= 0:
            continue
        if side == "long":
            if low <= stop_price:
                # Conservative branch: stop first even if this bar also reached take.
                return index, stop_price, "stop"
            if high >= take_price:
                return index, take_price, "take"
        else:
            if high >= stop_price:
                return index, stop_price, "stop"
            if low <= take_price:
                return index, take_price, "take"

    close_price = _as_float(closes[deadline])
    if close_price > 0:
        if force_session_close and sessions and deadline < entry_index + bars_ahead:
            return deadline, close_price, "session_close"
        return deadline, close_price, ("time" if deadline < last_index else "end_of_data")
    return deadline, 0.0, "end_of_data"


def _position_size(*, price: float, volume: float, params: StrategyParams) -> int:
    """Whole lots that fit both the liquidity cap and the available capital."""
    if price <= 0 or volume <= 0:
        return 0
    liquidity_cap = volume * params.max_participation
    capital_cap = (params.capital * params.capital_fraction) / price
    raw_units = min(liquidity_cap, capital_cap)
    lots = int(raw_units // params.lot_size)
    return max(0, lots) * params.lot_size


def _infer_interval_minutes(frame: pl.DataFrame) -> int:
    if "interval_min" in frame.columns and frame.height:
        values = {int(value) for value in frame.get_column("interval_min").to_list() if value}
        if len(values) == 1:
            return values.pop()
    timestamps = frame.get_column("ts").to_list()
    if len(timestamps) >= 2:
        from ..timeutil import from_iso

        try:
            delta = int((from_iso(_iso(timestamps[1])) - from_iso(_iso(timestamps[0]))).total_seconds() // 60)
        except ValueError:
            return 1
        if delta > 0:
            return delta
    return 1


def _as_float(value: object) -> float:
    if value is None:
        return 0.0
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _iso(value: object) -> str:
    if value is None:
        return ""
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return str(isoformat()).replace("+00:00", "Z")
    return str(value)


__all__ = [
    "ExitReason",
    "LONG",
    "NO_SIGNAL",
    "SHORT",
    "STRATEGY_NAMES",
    "Side",
    "StrategyName",
    "StrategyParams",
    "Trade",
    "compute_signal",
    "prepare_signal_series",
    "simulate_from_series",
    "simulate_strategy",
    "strategy_params_for_preset",
    "strategy_trade_summary",
]
