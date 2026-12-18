"""Historical screener engine.

Pipeline per cutoff (spec §5):

1. **point-in-time universe.** Membership is derived only from data whose
   ``available_at`` is at or before the cutoff. Because ISS serves no archival
   constituent list, the run sets ``survivorship_bias=True`` explicitly instead
   of quietly pretending the current catalog is historical;
2. **tradability filter.** minimum observations, maximum gap ratio, staleness,
   trading status, lot size and available capital — thin/illiquid names are
   excluded *with a reason*, never silently dropped;
3. **causal factors** (:mod:`traider.screener.factors`);
4. **pre-declared strategies** evaluated at every horizon
   ``5, 15, 30, 60, 120, 180, 360`` minutes with next-bar execution, costs,
   liquidity caps and conservative stop/take ordering
   (:mod:`traider.screener.strategies`);
5. **chronological walk-forward split** (train / validation / test). Weights are
   selected on train+validation only; the test split is reported, never used to
   choose anything;
6. **per-strategy metrics** (net expectancy, median trade return, share of
   positive windows, max drawdown, turnover, trade count, uncertainty) and the
   composite score from :mod:`traider.screener.scoring`.

The job handler is :func:`run_screener` (kind ``screener_run``) and it persists
its payload to ``screener_runs``.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import polars as pl

from ..config import get_settings
from ..datastore import BarStore
from ..db import Database, get_databases
from ..errors import FieldError, TraiderError, ValidationError
from ..ids import new_id
from ..jobs import JobContext
from ..timeutil import MSK, from_iso, to_iso, utc_now
from .factors import FactorParams, assert_factors_causal, compute_factors
from .edge import DEFAULT_SEED as EDGE_SEED
from .edge import LOWER_QUANTILE, MIN_BLOCKS, assess_edge

#: Rank penalty when a candidate has too few blocks for any lower bound. It is
#: larger than any realistic per-trade edge so "unknown" never beats "measured".
EDGE_INSUFFICIENT_PENALTY = 1_000.0
from .scoring import (
    FITTABLE_SPLITS,
    SPLIT_TEST,
    SPLIT_TRAIN,
    SPLIT_VALIDATION,
    ScoringParams,
    candidate_weights,
    score_rows,
    select_weights,
    weights_report,
)
from .strategies import (
    STRATEGY_NAMES,
    StrategyParams,
    Trade,
    compute_signal,
    prepare_signal_series,
    simulate_from_series,
    simulate_strategy,
    strategy_params_for_preset,
)

#: Trading day length used to convert a horizon in days into minutes:
#: the MOEX main session 10:00–18:40 MSK (520 minutes).
TRADING_MINUTES_PER_DAY = 520

#: Horizons the screener accepts, in trading days.
SCREENER_HORIZON_DAYS: tuple[int, ...] = (1, 3, 5, 10, 20, 30)

#: Default horizon in trading days.
DEFAULT_SCREENER_HORIZON_DAYS = 5

#: Horizons the screener evaluates, in minutes (legacy minute grid used by
#: research/renderers; day-based screener runs convert via TRADING_MINUTES_PER_DAY).
SCREENER_HORIZONS: tuple[int, ...] = (5, 15, 30, 60, 120, 180, 360)

#: Внутридневная сетка удержания: от 15 минут до 6 часов торговли за один вход.
#: Верхняя граница — ровно одна торговая сессия 10:00–18:40, поэтому позиция не
#: переносится через ночь.
INTRADAY_HORIZONS: tuple[int, ...] = (
    15,
    30,
    45,
    60,
    90,
    120,
    150,
    180,
    210,
    240,
    270,
    300,
    330,
    360,
)

#: Горизонты, по которым отчёт строит срезы «вход × удержание».
INTRADAY_REPORT_HORIZONS: tuple[int, ...] = (15, 30, 60, 120, 180, 240, 300, 360)

#: Допустимый диапазон удержания одного входа, в минутах.
MIN_INTRADAY_HORIZON_MIN = 15
MAX_INTRADAY_HORIZON_MIN = 360

#: Horizons in minutes for the day-based screener grid.
SCREENER_HORIZONS_MINUTES: tuple[int, ...] = tuple(
    days * TRADING_MINUTES_PER_DAY for days in SCREENER_HORIZON_DAYS
)

#: Presets accepted by the API.
SCREENER_PRESETS: tuple[str, ...] = (
    "balanced",
    "volatile",
    "liquid",
    "intraday",
    "scalp",
)

#: Fraction of the window reserved for test, then for validation.
TEST_FRACTION = 0.2
VALIDATION_FRACTION = 0.2

#: Default lookback window of a screener run.
DEFAULT_LOOKBACK_DAYS = 30

#: The screener works on hourly candles by default: the 1-minute ISS series is
#: aggregated locally, so no separate source interval is needed.
DEFAULT_SCREENER_INTERVAL_MIN = 60

#: Default forecast horizon; matches one trading day of the main session.
DEFAULT_SCREENER_HORIZON_MIN = DEFAULT_SCREENER_HORIZON_DAYS * TRADING_MINUTES_PER_DAY

#: Default staleness bound. It must scale with the bar interval: a fresh hourly
#: bar is up to an hour old right after it closes, plus the source delay.
DEFAULT_MAX_STALENESS_MULTIPLE = 2

#: Upper bound of instruments prepared automatically inside one screener job.
AUTO_PREPARE_UNIVERSE_LIMIT = 50

#: How many of the most liquid MOEX stocks a whole-market run evaluates.
WHOLE_MARKET_LIMIT = 50

#: Третий эшелон: сколько верхних бумаг по обороту пропустить, чтобы не брать
#: голубые фишки (доля списка и абсолютный минимум).
ECHELON3_SKIP_SHARE = 0.10
ECHELON3_SKIP_TOP = 10

#: Universe values accepted by a run: stored history only (default), the whole
#: MOEX catalogue ranked by the exchange's own day turnover, or the third echelon
#: (everything that trades but is not a blue chip).
SCREENER_UNIVERSES: tuple[str, ...] = ("history", "all", "echelon3")

#: Внутридневной режим: одно удержание, от 15 минут до 6 часов торговли.
#: ``True`` означает, что горизонты задаются в минутах (``horizons``) и позиция
#: принудительно закрывается не позже конца сессии.
SCREENER_MODES: tuple[str, ...] = ("daily", "intraday")

#: Minimum bars an instrument must have at a cutoff to be considered at all.
DEFAULT_MIN_OBSERVATIONS = 120

#: The one disclaimer every run must carry: ISS publishes only the *current*
#: catalog, so historical index/board membership cannot be reconstructed.
SURVIVORSHIP_REASON = (
    "ISS не предоставляет архивный состав индексов и режимов торгов, поэтому "
    "вселенная строится из текущего справочника; историческая принадлежность "
    "инструментов рынку не подтверждена."
)


@dataclass(frozen=True, slots=True)
class ScreenerRequest:
    """Validated ``screener_run`` request."""

    interval_min: int = DEFAULT_SCREENER_INTERVAL_MIN
    horizon_min: int = DEFAULT_SCREENER_HORIZON_MIN
    horizon_days: int | None = DEFAULT_SCREENER_HORIZON_DAYS
    positions: int = 5
    candidates: int = 20
    preset: str = "balanced"
    lookback_days: int = DEFAULT_LOOKBACK_DAYS
    min_observations: int = DEFAULT_MIN_OBSERVATIONS
    max_gap_ratio: float = 0.35
    max_staleness_minutes: int = DEFAULT_SCREENER_INTERVAL_MIN * DEFAULT_MAX_STALENESS_MULTIPLE
    capital: float = 100_000.0
    instrument_ids: list[str] | None = None
    horizons: tuple[int, ...] = (DEFAULT_SCREENER_HORIZON_MIN,)
    as_of: str | None = None
    auto_prepare: bool = True
    universe: str = "history"
    #: Extra margin over costs a candidate must clear in its lower bound (§5).
    edge_buffer_bps: float = 5.0
    #: Independent session blocks required before a bound is reported at all.
    min_edge_blocks: int = MIN_BLOCKS
    #: ``daily`` — прежнее поведение; ``intraday`` — сетка 15…360 минут и запрет
    #: переноса позиции через ночь.
    mode: str = "daily"
    #: Требовать закрытия внутри той же сессии (для ``intraday`` — всегда).
    force_session_close: bool = True
    #: Список стратегий, если пользователь хочет ограничить перебор (None — все).
    strategies: tuple[str, ...] = ()

    @classmethod
    def parse(cls, raw: dict[str, Any] | None) -> ScreenerRequest:
        from ..market.resample import validate_interval

        request = dict(raw or {})
        interval_min = validate_interval(
            int(request.get("interval_min", DEFAULT_SCREENER_INTERVAL_MIN) or DEFAULT_SCREENER_INTERVAL_MIN)
        )
        mode = str(request.get("mode") or ("intraday" if "horizons_min" in request else "daily"))
        mode = mode.strip().lower()
        if mode not in SCREENER_MODES:
            raise ValidationError(
                f"unknown mode {mode!r}",
                code="invalid_mode",
                field_errors=[_fe("mode", f"допустимо: {list(SCREENER_MODES)}")],
            )
        raw_days = request.get("horizons_days")
        raw_horizon_days = request.get("horizon_days")
        raw_minutes = request.get("horizons_min")
        legacy_requested = "horizons" in request or "horizon_min" in request
        horizon_days: int | None
        if mode == "intraday" or raw_minutes is not None:
            # Внутридневной режим: горизонты — минуты удержания от 15 до 360.
            horizons = _parse_intraday_horizons(raw_minutes)
            horizon_min = int(request.get("horizon_min") or horizons[-1])
            if horizon_min <= 0:
                horizon_min = horizons[-1]
            if horizon_min not in horizons:
                horizons = tuple(sorted({*horizons, horizon_min}))
            horizon_days = None
            mode = "intraday"
        elif raw_days is not None or raw_horizon_days is not None:
            days = _parse_horizon_days(raw_days, raw_horizon_days)
            horizon_days = (
                int(raw_horizon_days) if raw_horizon_days is not None else days[0]
            )
            horizons = tuple(sorted({*days, horizon_days}))
            horizons = tuple(day * TRADING_MINUTES_PER_DAY for day in horizons)
            horizon_min = horizon_days * TRADING_MINUTES_PER_DAY
        elif legacy_requested:
            # Legacy callers still send horizons in minutes.
            horizons = _parse_horizons(request.get("horizons"))
            horizon_min = int(
                request.get("horizon_min", DEFAULT_SCREENER_HORIZON_MIN)
                or DEFAULT_SCREENER_HORIZON_MIN
            )
            if horizon_min not in horizons:
                horizons = tuple(sorted({*horizons, horizon_min}))
            horizon_days = None
        else:
            horizon_days = DEFAULT_SCREENER_HORIZON_DAYS
            horizon_min = horizon_days * TRADING_MINUTES_PER_DAY
            horizons = (horizon_min,)

        positions = int(request.get("positions", 5) or 5)
        default_candidates = positions * 4
        candidates = int(
            request.get("candidates", request.get("k_candidates", default_candidates))
            or default_candidates
        )
        if positions < 1 or positions > 50:
            raise ValidationError(
                "positions must be between 1 and 50",
                code="invalid_positions",
                field_errors=[_fe("positions", "допустимо от 1 до 50")],
            )
        if candidates < positions:
            raise ValidationError(
                "candidates must be >= positions",
                code="invalid_candidates",
                field_errors=[_fe("candidates", "K не может быть меньше N")],
            )
        if candidates > 200:
            raise ValidationError(
                "candidates must be <= 200",
                code="invalid_candidates",
                field_errors=[_fe("candidates", "не более 200 кандидатов")],
            )

        preset = str(request.get("preset", "balanced") or "balanced").strip().lower()
        if preset not in SCREENER_PRESETS:
            raise ValidationError(
                f"unknown preset {preset!r}",
                code="invalid_preset",
                field_errors=[_fe("preset", f"допустимо: {list(SCREENER_PRESETS)}")],
            )

        universe = str(request.get("universe") or "history").strip().lower()
        if universe not in SCREENER_UNIVERSES:
            raise ValidationError(
                f"unknown universe {universe!r}",
                code="invalid_universe",
                field_errors=[_fe("universe", f"допустимо: {list(SCREENER_UNIVERSES)}")],
            )

        lookback = int(request.get("lookback_days", DEFAULT_LOOKBACK_DAYS) or DEFAULT_LOOKBACK_DAYS)
        if lookback < 3:
            raise ValidationError(
                "lookback_days must be at least 3",
                code="invalid_lookback",
                field_errors=[_fe("lookback_days", "минимум 3 дня для walk-forward")],
            )
        if lookback > 730:
            raise ValidationError(
                "lookback_days must not exceed 730",
                code="invalid_lookback",
                field_errors=[_fe("lookback_days", "не более 730 дней")],
            )

        raw_ids = request.get("instrument_ids")
        instrument_ids: list[str] | None = None
        if raw_ids:
            if not isinstance(raw_ids, (list, tuple)) or not all(isinstance(item, str) for item in raw_ids):
                raise ValidationError(
                    "instrument_ids must be a list of ids",
                    code="invalid_instruments",
                    field_errors=[_fe("instrument_ids", "ожидался список идентификаторов")],
                )
            instrument_ids = [item.strip() for item in raw_ids if item.strip()] or None

        raw_strategies = request.get("strategies")
        strategies: tuple[str, ...] = ()
        if raw_strategies:
            from .strategies import STRATEGY_NAMES

            if not isinstance(raw_strategies, (list, tuple)):
                raise ValidationError(
                    "strategies must be a list of rule names",
                    code="invalid_strategies",
                    field_errors=[_fe("strategies", "ожидался список правил")],
                )
            picked = tuple(
                str(item).strip() for item in raw_strategies if str(item).strip()
            )
            unknown = [item for item in picked if item not in STRATEGY_NAMES]
            if unknown:
                raise ValidationError(
                    f"unknown strategies: {unknown}",
                    code="invalid_strategies",
                    field_errors=[_fe("strategies", f"допустимо: {list(STRATEGY_NAMES)}")],
                )
            strategies = picked

        return cls(
            interval_min=interval_min,
            horizon_min=horizon_min,
            horizon_days=horizon_days,
            positions=positions,
            candidates=candidates,
            preset=preset,
            lookback_days=lookback,
            min_observations=int(
                request.get("min_observations", DEFAULT_MIN_OBSERVATIONS) or DEFAULT_MIN_OBSERVATIONS
            ),
            max_gap_ratio=float(request.get("max_gap_ratio", 0.35) or 0.35),
            max_staleness_minutes=int(
                request.get("max_staleness_minutes")
                or max(60, interval_min * DEFAULT_MAX_STALENESS_MULTIPLE)
            ),
            capital=float(request.get("capital", 100_000.0) or 100_000.0),
            instrument_ids=instrument_ids,
            horizons=horizons,
            as_of=request.get("as_of"),
            auto_prepare=bool(request.get("auto_prepare", True)),
            universe=universe,
            mode=mode,
            force_session_close=bool(request.get("force_session_close", True)),
            strategies=strategies,
        )

    @property
    def as_of_iso(self) -> str:
        if self.as_of:
            try:
                return to_iso(from_iso(self.as_of))  # type: ignore[return-value]
            except ValueError as exc:
                raise ValidationError(
                    "as_of must be an ISO-8601 UTC timestamp",
                    code="invalid_as_of",
                    field_errors=[_fe("as_of", "ожидался UTC ISO-8601")],
                ) from exc
        # A historical screener must run "as of the newest stored bar", not
        # as of the wall clock: otherwise any dataset not refreshed in the last
        # hour is excluded as stale and the run is empty even though it has
        # months of valid history. An explicit ``as_of`` still wins.
        cutoff = _latest_available_at()
        return to_iso(cutoff or utc_now())  # type: ignore[return-value]


def _latest_available_at() -> datetime | None:
    """Newest bar availability recorded in the local store.

    Used as the default decision moment of a historical run. Reads only local
    metadata (``bar_coverage``) — no network and no fabricated time.
    """
    try:
        rows = get_databases().market.query_all(
            "SELECT MAX(available_at) AS latest FROM bar_coverage"
        )
    except Exception:  # noqa: BLE001 - an uninitialised store must not break parse
        return None
    if not rows or not rows[0]["latest"]:
        return None
    try:
        return from_iso(str(rows[0]["latest"]))
    except ValueError:
        return None


@dataclass(slots=True)
class InstrumentData:
    """Bars plus catalog metadata for one instrument (cutoff-filtered)."""

    instrument_id: str
    secid: str
    short_name: str
    trading_status: str
    lot_size: int
    bars: pl.DataFrame


@dataclass(slots=True)
class ExclusionRecord:
    instrument_id: str
    secid: str
    reason: str
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "secid": self.secid,
            "reason": self.reason,
            "detail": self.detail,
        }


def run_screener(ctx: JobContext) -> dict[str, Any]:
    """Historical screener job handler (kind ``screener_run``)."""
    raw_request = dict(ctx.request or {})
    parsed = ScreenerRequest.parse(raw_request)
    as_of_iso = parsed.as_of_iso
    # The router pre-allocates the run id and inserts a ``queued`` row so the UI
    # can poll ``GET /api/screeners/runs/{run_id}`` immediately after 202.
    run_id = str(raw_request.get("run_id") or new_id("scr"))
    models_db = get_databases().models
    created_at = to_iso(utc_now())

    models_db.execute(
        "INSERT INTO screener_runs(run_id, job_id, status, as_of, preset, horizon_min,"
        " interval_min, positions, params, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(run_id) DO UPDATE SET job_id=excluded.job_id, status=excluded.status,"
        " as_of=excluded.as_of, params=excluded.params",
        (
            run_id,
            ctx.job_id,
            "running",
            as_of_iso,
            parsed.preset,
            parsed.horizon_min,
            parsed.interval_min,
            parsed.positions,
            json.dumps(_request_payload(parsed), ensure_ascii=False, default=str),
            created_at,
        ),
    )

    try:
        payload = execute_screener(ctx, parsed, run_id=run_id)
    except Exception as exc:
        models_db.execute(
            "UPDATE screener_runs SET status=?, error=?, finished_at=? WHERE run_id=?",
            ("failed", f"{type(exc).__name__}: {exc}", to_iso(utc_now()), run_id),
        )
        raise

    if payload["status"] == "empty":
        models_db.execute(
            "UPDATE screener_runs SET status=?, finished_at=?, results=?, excluded=?, summary=?,"
            " horizon_table=?, mode=? WHERE run_id=?",
            (
                "empty",
                to_iso(utc_now()),
                json.dumps(payload.get("results", []), ensure_ascii=False, default=str),
                json.dumps(payload.get("excluded", []), ensure_ascii=False, default=str),
                json.dumps(payload.get("summary", {}), ensure_ascii=False, default=str),
                json.dumps(payload.get("horizon_table", {}), ensure_ascii=False, default=str),
                parsed.mode,
                run_id,
            ),
        )
        return payload

    models_db.execute(
        "UPDATE screener_runs SET status=?, finished_at=?, results=?, excluded=?, summary=?,"
        " horizon_table=?, mode=? WHERE run_id=?",
        (
            "complete",
            to_iso(utc_now()),
            json.dumps(payload["results"], ensure_ascii=False, default=str),
            json.dumps(payload["excluded"], ensure_ascii=False, default=str),
            json.dumps(payload["summary"], ensure_ascii=False, default=str),
            json.dumps(payload.get("horizon_table", {}), ensure_ascii=False, default=str),
            parsed.mode,
            run_id,
        ),
    )
    return payload


def queued_run_row(
    *,
    run_id: str,
    job_id: str,
    request: ScreenerRequest,
    models_db: Database | None = None,
) -> None:
    """Insert the ``queued`` row for a just-submitted run (router-side)."""
    db = models_db or get_databases().models
    db.execute(
        "INSERT INTO screener_runs(run_id, job_id, status, as_of, preset, horizon_min,"
        " interval_min, positions, params, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(run_id) DO NOTHING",
        (
            run_id,
            job_id,
            "queued",
            request.as_of_iso,
            request.preset,
            request.horizon_min,
            request.interval_min,
            request.positions,
            json.dumps(_request_payload(request), ensure_ascii=False, default=str),
            to_iso(utc_now()),
        ),
    )


def execute_screener(
    ctx: JobContext | None, request: ScreenerRequest, *, run_id: str = ""
) -> dict[str, Any]:
    """Run the screener without touching the job system (used by tests)."""
    as_of = from_iso(request.as_of_iso)
    settings = get_settings()
    store = BarStore(settings.parquet_root)
    market_db = get_databases().market
    timings: dict[str, int] = {}

    def _mark(name: str, since: float) -> None:
        timings[name] = int(round((time.perf_counter() - since) * 1000.0))

    history_end = as_of
    history_start = as_of - timedelta(days=request.lookback_days)

    instruments = _load_instruments(market_db, request.instrument_ids)
    if not instruments:
        return _empty_payload(
            request=request,
            run_id=run_id,
            message="Справочник инструментов пуст: сначала обновите рынок",
            warning="Справочник MOEX пуст; скринер ничего не оценивал",
        )

    # Default universe: instruments that actually have stored history. Scanning
    # all 514 catalogue tickers on a 3-instrument store produced 511 identical
    # "нет истории" exclusions and drowned the real candidates. An explicit
    # ``instrument_ids`` list (the dataset's instruments) is always honoured.
    if not request.instrument_ids:
        if request.universe in {"all", "echelon3"}:
            if request.as_of or as_of.astimezone(MSK).date() < utc_now().astimezone(MSK).date():
                instruments = _historical_universe(instruments, store, as_of, request.interval_min,
                                                   echelon3=request.universe == "echelon3")
            else:
                instruments = _whole_market_universe(instruments, echelon3=request.universe == "echelon3")
        else:
            with_history = _instruments_with_any_bars(market_db, instruments)
            if with_history:
                instruments = with_history

    if ctx is not None:
        ctx.progress(0.05, stage="Подготовка данных", message=f"Инструментов: {len(instruments)}")

    # Instruments with no stored history yet would otherwise all land in
    # ``excluded`` with "prepare the data" and make the run useless. Download
    # the missing window honestly (1-minute ISS source, bounded universe) and
    # only then read the bars. The job slot is already the heavy one, so this
    # does not compete with anything else.
    prepared = 0
    if request.auto_prepare:
        prep_started = time.perf_counter()
        prepared = _prepare_missing_history(
            ctx,
            request=request,
            instruments=instruments,
            market_db=market_db,
            store=store,
            history_start=history_start,
            history_end=history_end,
        )
        _mark("prepare_ms", prep_started)
        if prepared and ctx is not None:
            ctx.progress(0.05, stage="Подготовка данных", message=f"Подготовлено инструментов: {prepared}")

    read_started = time.perf_counter()
    datasets: list[InstrumentData] = []
    excluded: list[ExclusionRecord] = []
    for index, instrument in enumerate(instruments):
        if ctx is not None:
            ctx.check_cancelled()
            if index % 10 == 0:
                ctx.progress(
                    0.05 + 0.25 * (index / max(1, len(instruments))),
                    stage="Чтение истории",
                    message=f"{instrument['secid']} ({index + 1}/{len(instruments)})",
                )
        frame = store.read_bars(
            instrument["instrument_id"],
            request.interval_min,
            start_day=history_start.date(),
            end_day=history_end.date(),
            cutoff=request.as_of_iso,
        )
        if frame.height == 0:
            excluded.append(
                ExclusionRecord(
                    instrument_id=instrument["instrument_id"],
                    secid=instrument["secid"],
                    reason="Нет истории за выбранный период: сначала подготовьте данные",
                    detail={"interval_min": request.interval_min},
                )
            )
            continue
        datasets.append(
            InstrumentData(
                instrument_id=instrument["instrument_id"],
                secid=instrument["secid"],
                short_name=instrument["short_name"],
                trading_status=instrument["trading_status"],
                lot_size=instrument["lot_size"],
                bars=frame,
            )
        )
    _mark("read_ms", read_started)

    if not datasets:
        payload = _empty_payload(
            request=request,
            run_id=run_id,
            message="Нет загруженной истории: сначала выполните «Подготовить историю»",
            warning="Для выбранного интервала нет баров",
            excluded=excluded,
        )
        payload["summary"]["timings_ms"] = timings
        return payload

    tradable, filtered_out = _apply_tradability(
        datasets, request=request, as_of=as_of
    )
    excluded.extend(filtered_out)

    if ctx is not None:
        ctx.progress(0.35, stage="Факторы", message=f"Торгуемых инструментов: {len(tradable)}")

    if not tradable:
        return _empty_payload(
            request=request,
            run_id=run_id,
            message="Ни один инструмент не прошёл фильтр торгуемости",
            warning="Фильтр торгуемости исключил все инструменты",
            excluded=excluded,
        )

    splits = _market_splits(tradable)
    trade_params = strategy_params_for_preset(
        request.preset,
        capital=request.capital,
        fee_profile=_active_fee_profile(),
        intraday=request.mode == "intraday",
    )
    factor_params = FactorParams()

    # One causality probe for the whole run: the factor definitions are shared by
    # every instrument, so verifying them once is enough and keeps the job fast.
    causality_ok = _verify_factors_causal(tradable[0].bars, factor_params)
    if not causality_ok:
        raise TraiderError(
            "Причинность факторов не подтверждена: расчёт остановлен",
            code="causality_violation",
            status_code=500,
            details={"reason": "factor values changed when future bars were removed"},
        )

    per_instrument: list[dict[str, Any]] = []
    eval_started = time.perf_counter()
    for index, data in enumerate(tradable):
        if ctx is not None:
            ctx.check_cancelled()
            if index % 5 == 0:
                ctx.progress(
                    0.35 + 0.45 * (index / max(1, len(tradable))),
                    stage="Оценка",
                    message=f"{data.secid} ({index + 1}/{len(tradable)})",
                )
        record = _evaluate_instrument(
            data,
            request=request,
            splits=splits,
            factor_params=factor_params,
            trade_params=trade_params,
            lot_size=data.lot_size,
        )
        if record is not None:
            per_instrument.append(record)
    _mark("evaluate_ms", eval_started)

    if not per_instrument:
        payload = _empty_payload(
            request=request,
            run_id=run_id,
            message="Стратегии не дали ни одной сделки на выбранных данных",
            warning="Все правила остались без сигналов: истории слишком мало",
            excluded=excluded,
        )
        payload["summary"]["universe_size"] = len(tradable)
        payload["summary"]["timings_ms"] = timings
        return payload

    scoring_started = time.perf_counter()
    if ctx is not None:
        ctx.progress(0.85, stage="Скоринг", message="Ранжирование по walk-forward")

    scoring_params = ScoringParams(min_trades=_min_trades_for(request))
    validation_rows = [row["validation"] for row in per_instrument if row["validation"]]
    train_rows = [row["train"] for row in per_instrument if row["train"]]
    weights, weights_meta = select_weights(
        candidate_weights(),
        train_rows=train_rows,
        validation_rows=validation_rows,
        positions=request.positions,
        params=scoring_params,
    )

    ranking_rows = [
        {
            "instrument_id": row["instrument_id"],
            "secid": row["secid"],
            "short_name": row["short_name"],
            "market_turnover": row.get("market_turnover", 0.0),
            "liquidity": row.get("market_turnover", 0.0),
            **row["validation"],
        }
        for row in per_instrument
        if row["validation"]
    ]
    scored = score_rows(ranking_rows, weights, scoring_params)
    score_by_id = {item["instrument_id"]: item for item in scored}

    results: list[dict[str, Any]] = []
    for row in per_instrument:
        score = score_by_id.get(row["instrument_id"], {})
        results.append(
            {
                "instrument_id": row["instrument_id"],
                "secid": row["secid"],
                "short_name": row["short_name"],
                "score": score.get("score", 0.0),
                "rank": score.get("rank"),
                "score_components": score.get("score_components", {}),
                "selection_reason": score.get(
                    "selection_reason", "Недостаточно данных для ранжирования."
                ),
                "horizon_min": row["horizon_min"],
                "horizon_days": _minutes_to_days(row["horizon_min"]),
                "strategy": row["strategy"],
                "net_expectancy": row["validation"].get("net_expectancy", 0.0),
                "median_trade_return": row["validation"].get("median_trade_return", 0.0),
                "share_positive_windows": row["validation"].get("share_positive_windows", 0.0),
                "max_drawdown": row["validation"].get("max_drawdown", 0.0),
                "turnover": row["validation"].get("turnover", 0.0),
                "trade_count": row["validation"].get("trade_count", 0),
                "uncertainty": row["validation"].get("uncertainty"),
                "liquidity": row.get("market_turnover", 0.0),
                "market_turnover": row.get("market_turnover", 0.0),
                "bar_count": row.get("bar_count", 0),
                "horizons": row["horizons"],
                "train": row["train"],
                "validation": row["validation"],
                "test": row["test"],
                "freshness": row["freshness"],
            }
        )

    results.sort(key=lambda item: (-float(item["score"]), str(item["instrument_id"])))
    for position, item in enumerate(results, start=1):
        item["rank"] = position

    selected = results[: request.positions]
    _mark("scoring_ms", scoring_started)
    # Матрица «правило × удержание» поднимается на уровень прогона: браузер не
    # должен складывать её из кандидатов, иначе два экрана посчитают её по-разному.
    run_horizon_table = _aggregate_horizon_tables(per_instrument)
    summary = {
        "universe_size": len(tradable),
        "evaluated": len(per_instrument),
        "excluded_count": len(excluded),
        "positions": len(selected),
        "candidates": request.candidates,
        "horizon_days": request.horizon_days,
        "horizons": list(request.horizons),
        "timings_ms": timings,
        "splits": {
            "train": {"start": splits["train_start"], "end": splits["train_end"]},
            "validation": {"start": splits["validation_start"], "end": splits["validation_end"]},
            "test": {"start": splits["test_start"], "end": splits["test_end"]},
        },
        "scoring": weights_report(weights),
        "weights_selection": weights_meta,
        "costs": {
            "commission_bps": trade_params.commission_bps,
            "slippage_bps": trade_params.slippage_bps,
            "commission_buy_bps": trade_params.commission_buy_bps,
            "commission_sell_bps": trade_params.commission_sell_bps,
            "slippage_buy_bps": trade_params.slippage_buy_bps,
            "slippage_sell_bps": trade_params.slippage_sell_bps,
            "round_trip_bps": trade_params.round_trip_cost_bps,
            "max_participation": trade_params.max_participation,
            "fee_profile": {
                "profile_id": trade_params.fee_profile_id,
                "version": trade_params.fee_profile_version,
                "status": trade_params.fee_profile_status,
                "is_confirmed_tariff": trade_params.fee_profile_status == "confirmed",
            },
        },
        "execution": "Следующий бар после сигнала (open), стоп раньше тейка в одном баре",
        "survivorship_bias": True,
        "survivorship_bias_reason": SURVIVORSHIP_REASON,
        "test_split_used_for_fit": False,
        "message": (
            f"Отобрано {len(selected)} из {len(tradable)} торгуемых инструментов; "
            f"исключено {len(excluded)}"
        ),
    }

    if ctx is not None:
        ctx.progress(0.95, stage="Скоринг", message="Готово")

    return {
        "run_id": run_id,
        "status": "complete",
        "as_of": request.as_of_iso,
        "preset": request.preset,
        "interval_min": request.interval_min,
        "horizon_min": request.horizon_min,
        "horizon_days": request.horizon_days,
        "positions": request.positions,
        "results": results,
        "selected": selected,
        "excluded": [item.as_dict() for item in excluded],
        "horizon_table": run_horizon_table,
        "mode": request.mode,
        "summary": summary,
        "survivorship_bias": True,
        "survivorship_bias_reason": SURVIVORSHIP_REASON,
        "universe_policy": "point-in-time по available_at; состав из текущего справочника",
        "warnings": _run_warnings(tradable=tradable, excluded=excluded, splits=splits),
        "created_at": to_iso(utc_now()),
    }


def _active_fee_profile():
    """The newest saved fee scenario, or the labelled default when none exists.

    The screener must price every trade with the same versioned scenario the lab
    and the settings screen use; a missing table (fresh install, read-only test
    run) falls back to the documented assumption rather than to an invented rate.
    """
    from ..research import fees as FEES

    try:
        row = get_databases().models.query_one(
            "SELECT payload FROM fee_profiles ORDER BY created_at DESC, version DESC LIMIT 1"
        )
    except Exception:  # noqa: BLE001 - no table yet means "no saved scenario"
        return FEES.profile_from_payload(None)
    if row is None:
        return FEES.profile_from_payload(None)
    try:
        return FEES.profile_from_spec(json.loads(str(row["payload"])))
    except (json.JSONDecodeError, ValueError, TypeError):
        return FEES.profile_from_payload(None)


def _prepare_missing_history(
    ctx: JobContext | None,
    *,
    request: ScreenerRequest,
    instruments: Sequence[dict[str, Any]],
    market_db: Database,
    store: BarStore,
    history_start: datetime,
    history_end: datetime,
) -> int:
    """Download history for instruments that have no bars in the window.

    Bounded to :data:`AUTO_PREPARE_UNIVERSE_LIMIT` instruments per run and
    skipped entirely when a job context is absent (unit tests, read-only use).
    An explicit ``instrument_ids`` list is trusted as-is: a caller who names
    instruments controls the cost of the run.
    """
    if ctx is None:
        return 0
    # 1. Cheap path first: 1-minute bars may already be stored (a 5m dataset,
    #    a previous sync) while the requested timeframe does not exist yet.
    #    Aggregation is local and must not hit the network again.
    from ..market.sync import SyncRequest, ensure_interval_history, sync_history

    missing = _instruments_without_bars(
        market_db, store, instruments, request, history_start, history_end
    )
    if not missing:
        return 0
    ctx.progress(0.01, stage="Подготовка данных", message="Сборка таймфрейма из 1-мин баров")
    ensure_interval_history(
        instrument_ids=[str(item["instrument_id"]) for item in missing],
        start_day=history_start.date(),
        end_day=history_end.date(),
        interval_min=request.interval_min,
    )

    missing = _instruments_without_bars(
        market_db, store, instruments, request, history_start, history_end
    )
    if not missing:
        return 0
    selected = missing if request.instrument_ids else missing[:AUTO_PREPARE_UNIVERSE_LIMIT]
    if not selected:
        return 0

    ctx.progress(
        0.02,
        stage="Подготовка данных",
        message=f"Загрузка истории: {len(selected)} из {len(instruments)}",
    )
    parsed = SyncRequest(
        interval_min=1,
        start_day=history_start.date(),
        end_day=history_end.date(),
        instrument_ids=[str(item["instrument_id"]) for item in selected],
        force=False,
        max_pages=200,
    )
    detail = sync_history(ctx, parsed)
    return int(detail.get("instruments_synced") or 0)


def _instruments_with_any_bars(
    market_db: Database, instruments: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Instrument rows that own at least one stored bar (any interval).

    Uses the indexed ``bar_coverage`` table instead of walking the parquet
    filesystem; falls back to the caller's list when coverage is empty so a
    store written without coverage metadata still works.
    """
    try:
        rows = market_db.query_all(
            "SELECT DISTINCT instrument_id FROM bar_coverage WHERE bar_count > 0"
        )
    except Exception:  # noqa: BLE001 - missing metadata must not stop the run
        return []
    available = {str(row["instrument_id"]) for row in rows}
    if not available:
        return []
    return [item for item in instruments if str(item["instrument_id"]) in available]


def _historical_universe(instruments, store, as_of, interval_min, *, echelon3=False):
    """Use only the last common published session, never today's ISS snapshot."""
    day = as_of.astimezone(MSK).date()
    totals = {}
    for item in instruments:
        frame = store.read_bars(item["instrument_id"], interval_min, start_day=day-timedelta(days=7),
                                end_day=day, cutoff=to_iso(as_of))
        for row in frame.iter_rows(named=True):
            if row["ts"] + timedelta(minutes=interval_min) > as_of:
                continue
            key = row["ts"].astimezone(MSK).date()
            symbol = item["instrument_id"]
            value = float(row.get("value") or float(row["close"]) * float(row["volume"]))
            if math.isfinite(value) and value > 0:
                amounts = totals.setdefault(key, {})
                amounts[symbol] = amounts.get(symbol, 0.) + value
    if not totals:
        return []
    amounts = totals[max(totals)]
    ranked = sorted((i for i in instruments if i["instrument_id"] in amounts),
                    key=lambda i: -amounts[i["instrument_id"]])
    skip = max(ECHELON3_SKIP_TOP, int(len(ranked)*ECHELON3_SKIP_SHARE)) if echelon3 else 0
    return ranked[skip:skip+WHOLE_MARKET_LIMIT]


def _whole_market_universe(
    instruments: Sequence[dict[str, Any]],
    *,
    echelon3: bool = False,
) -> list[dict[str, Any]]:
    """Most liquid MOEX stocks by today's exchange turnover (ISS ``VALTODAY``).

    The run then evaluates this bounded top list, so a whole-market scan stays
    inside the heavy-job budget while still ranking the exchange's real leaders
    instead of an arbitrary catalogue slice. If the bulk market-data request
    fails, the catalogue is returned unchanged and the usual history-based
    filtering decides.

    ``echelon3=True`` — третий эшелон: те же обороты, но отбрасываются бумаги из
    верхней части списка по обороту. Это не «самые большие» бумаги, а именно
    «прочие торгуемые»: они дают волатильность для внутридневных сделок, но
    требуют ограниченного участия в объёме, иначе исполнение становится
    фиктивным.
    """
    from ..market.iss import MoexClient, rows_to_dicts

    try:
        block = MoexClient().fetch_marketdata()
    except Exception:  # noqa: BLE001 - a market-wide scan must not die on quotes
        return list(instruments)

    turnover: dict[str, float] = {}
    for row in rows_to_dicts(block):
        secid = str(row.get("SECID") or "").strip().upper()
        if not secid:
            continue
        raw = row.get("VALTODAY")
        try:
            value = float(str(raw).replace(",", ".")) if raw not in (None, "") else 0.0
        except ValueError:
            value = 0.0
        if math.isfinite(value) and value > 0:
            turnover[secid] = value
    if not turnover:
        return list(instruments)

    ranked = sorted(instruments, key=lambda item: -turnover.get(str(item["secid"]).upper(), 0.0))
    if not echelon3:
        return ranked[:WHOLE_MARKET_LIMIT]
    # Третий эшелон: пропускаем верхние 10% по обороту (голубые фишки) и берём
    # следующий блок. Срез по обороту, а не по индексу: индексный состав ISS
    # не отдаёт.
    skip = max(ECHELON3_SKIP_TOP, int(len(ranked) * ECHELON3_SKIP_SHARE))
    return ranked[skip : skip + WHOLE_MARKET_LIMIT]


def _instruments_without_bars(
    market_db: Database,
    store: BarStore,
    instruments: Sequence[dict[str, Any]],
    request: ScreenerRequest,
    history_start: datetime,
    history_end: datetime,
) -> list[dict[str, Any]]:
    """Instruments with no bars in the window, resolved from ``bar_coverage``.

    Only falls back to reading parquet when coverage metadata is missing for the
    whole window, so a warm store performs a single SQL query instead of one
    file read per instrument.
    """
    start_day = history_start.date().isoformat()
    end_day = history_end.date().isoformat()
    try:
        rows = market_db.query_all(
            "SELECT DISTINCT instrument_id FROM bar_coverage"
            " WHERE interval_min=? AND day>=? AND day<=? AND bar_count>0",
            (request.interval_min, start_day, end_day),
        )
    except Exception:  # noqa: BLE001 - fall back to a direct read below
        rows = []
    covered = {str(row["instrument_id"]) for row in rows}
    if covered:
        return [item for item in instruments if str(item["instrument_id"]) not in covered]
    # Coverage may only be missing for this interval while other intervals have
    # metadata; do not trust an empty set blindly — verify by reading.
    any_coverage = False
    try:
        any_coverage = bool(
            market_db.scalar(
                "SELECT COUNT(*) FROM bar_coverage WHERE day>=? AND day<=?",
                (start_day, end_day),
            )
        )
    except Exception:  # noqa: BLE001
        any_coverage = False
    if any_coverage:
        return list(instruments)
    missing: list[dict[str, Any]] = []
    for instrument in instruments:
        if not store.read_bars(
            instrument["instrument_id"],
            request.interval_min,
            start_day=history_start.date(),
            end_day=history_end.date(),
        ).height:
            missing.append(instrument)
    return missing


# ---------------------------------------------------------------------------
# Loading and filtering
# ---------------------------------------------------------------------------


def _load_instruments(market_db: Database, instrument_ids: list[str] | None) -> list[dict[str, Any]]:
    if instrument_ids:
        placeholders = ",".join("?" for _ in instrument_ids)
        rows = market_db.query_all(
            "SELECT instrument_id, secid, short_name, trading_status, lot_size FROM instruments"
            # noqa: S608 - the only interpolation is a list of placeholders
            f" WHERE instrument_id IN ({placeholders}) ORDER BY instrument_id",
            instrument_ids,
        )
    else:
        rows = market_db.query_all(
            "SELECT instrument_id, secid, short_name, trading_status, lot_size FROM instruments"
            " ORDER BY instrument_id"
        )
    return [
        {
            "instrument_id": str(row["instrument_id"]),
            "secid": str(row["secid"]),
            "short_name": str(row["short_name"] or ""),
            "trading_status": str(row["trading_status"] or "unknown"),
            "lot_size": int(row["lot_size"] or 1),
        }
        for row in rows
    ]


def _apply_tradability(
    datasets: Sequence[InstrumentData],
    *,
    request: ScreenerRequest,
    as_of: datetime,
) -> tuple[list[InstrumentData], list[ExclusionRecord]]:
    """Split into tradable instruments and explicit exclusion reasons."""
    from ..market.sync import TRADABLE_STATUSES

    tradable: list[InstrumentData] = []
    excluded: list[ExclusionRecord] = []
    tradable_statuses = {status.lower() for status in TRADABLE_STATUSES}

    for data in datasets:
        frame = data.bars
        observations = frame.height
        entry = {
            "instrument_id": data.instrument_id,
            "secid": data.secid,
        }

        if data.trading_status.lower() not in tradable_statuses:
            excluded.append(
                ExclusionRecord(
                    **entry,
                    reason="Торговый статус не допускает сделку",
                    detail={"trading_status": data.trading_status},
                )
            )
            continue

        if observations < request.min_observations:
            excluded.append(
                ExclusionRecord(
                    **entry,
                    reason="Слишком мало наблюдений",
                    detail={"observations": observations, "min_observations": request.min_observations},
                )
            )
            continue

        gap_ratio = _gap_ratio(frame)
        if gap_ratio > request.max_gap_ratio:
            excluded.append(
                ExclusionRecord(
                    **entry,
                    reason="Слишком много пропусков в истории",
                    detail={"gap_ratio": round(gap_ratio, 4), "max_gap_ratio": request.max_gap_ratio},
                )
            )
            continue

        staleness = _staleness_minutes(frame, as_of=as_of)
        if staleness is not None and staleness > request.max_staleness_minutes:
            excluded.append(
                ExclusionRecord(
                    **entry,
                    reason="Данные устарели относительно момента решения",
                    detail={
                        "staleness_minutes": staleness,
                        "max_staleness_minutes": request.max_staleness_minutes,
                    },
                )
            )
            continue

        lot_cost = _last_price(frame) * max(1, data.lot_size)
        if lot_cost > request.capital:
            excluded.append(
                ExclusionRecord(
                    **entry,
                    reason="Стоимость лота выше доступного капитала",
                    detail={"lot_cost": round(lot_cost, 4), "capital": request.capital},
                )
            )
            continue

        turnover = _mean_turnover(frame)
        if turnover <= 0:
            excluded.append(
                ExclusionRecord(
                    **entry,
                    reason="Нет оборота: инструмент неликвиден",
                    detail={"mean_turnover": turnover},
                )
            )
            continue

        tradable.append(data)
    return tradable, excluded


def _gap_ratio(frame: pl.DataFrame) -> float:
    """Share of missing bar slots **inside** trading sessions.

    Overnight, weekend and lunch breaks are not missing data — they are when the
    exchange is closed. Counting them made every instrument look 40%+ incomplete
    and the screener excluded the entire universe. Only consecutive bars that
    belong to the same session (same trading day, same session window) can be
    separated by a real hole, so gaps are measured there.
    """
    if frame.height < 3:
        return 1.0
    stamps = frame.get_column("ts").to_list()
    steps: list[float] = []
    for previous, current in zip(stamps[:-1], stamps[1:], strict=True):
        try:
            delta = (current - previous).total_seconds() / 60.0
        except (AttributeError, TypeError):
            continue
        if delta > 0:
            steps.append(delta)
    if not steps:
        return 1.0
    base = _median_float(steps)
    if base <= 0:
        return 1.0
    expected_slots = 0
    missing_slots = 0
    for previous, current, step in zip(stamps[:-1], stamps[1:], steps, strict=True):
        if not _same_session(previous, current):
            continue
        slots = max(1, int(round(step / base)))
        expected_slots += slots
        missing_slots += slots - 1
    return max(0.0, min(1.0, missing_slots / expected_slots)) if expected_slots else 0.0


def _same_session(previous: datetime, current: datetime) -> bool:
    """True when two bars sit in the same trading session on the same day.

    Uses the exchange-local session grid, so a 10:00→19:00 jump across the main
    break or a Friday→Monday jump is correctly treated as "closed", not "gap".
    """
    from ..market.resample import session_of
    from ..timeutil import MSK as _MSK

    try:
        left = previous.astimezone(_MSK)
        right = current.astimezone(_MSK)
    except (AttributeError, ValueError):
        return False
    if left.date() != right.date():
        return False
    return session_of(left) == session_of(right) != "off-session"


def _staleness_minutes(frame: pl.DataFrame, *, as_of: datetime) -> int | None:
    if frame.height == 0:
        return None
    last_available = frame.get_column("available_at").max()
    if last_available is None:
        return None
    try:
        delta = (as_of - last_available).total_seconds() / 60.0
    except TypeError:
        return None
    return int(max(0.0, delta))


def _last_price(frame: pl.DataFrame) -> float:
    if frame.height == 0:
        return 0.0
    value = frame.get_column("close").drop_nulls().tail(1)
    if value.len() == 0:
        return 0.0
    return _safe_float(value[0])


def _mean_turnover(frame: pl.DataFrame) -> float:
    if frame.height == 0:
        return 0.0
    value = frame.get_column("value").drop_nulls().mean()
    return _safe_float(value)


# ---------------------------------------------------------------------------
# Splits and evaluation
# ---------------------------------------------------------------------------


def _chronological_splits(frame: pl.DataFrame, *, request: ScreenerRequest) -> dict[str, str]:
    """Chronological train/validation/test boundaries from the newest bar."""
    timestamps = frame.get_column("ts").sort()
    return _splits_from_bounds(first=timestamps[0], last=timestamps[-1])


def _market_splits(instruments: Sequence[InstrumentData]) -> dict[str, str]:
    """Shared window boundaries for the whole run.

    The audit found the boundaries taken from ``tradable[0]`` — whichever
    instrument sorted first by id. Every other instrument was then bucketed
    against another security's first and last bar, so a name with a shorter or
    later-starting history had its trades assigned to the wrong window (or to a
    window that ended before it even traded). The run now uses one calendar
    spanning the whole evaluated set, which is what "the same period for every
    instrument" has to mean.
    """
    starts: list[Any] = []
    ends: list[Any] = []
    for data in instruments:
        if data.bars.height == 0:
            continue
        column = data.bars.get_column("ts").sort()
        starts.append(column[0])
        ends.append(column[-1])
    if not starts:
        raise TraiderError(
            "Нет баров для построения окон", code="no_bars_for_splits", status_code=409
        )
    return _splits_from_bounds(first=min(starts), last=max(ends))


def _splits_from_bounds(*, first: Any, last: Any) -> dict[str, str]:
    span = (last - first).total_seconds()
    if span <= 0:
        iso = to_iso(last) or ""
        return {
            "train_start": iso,
            "train_end": iso,
            "validation_start": iso,
            "validation_end": iso,
            "test_start": iso,
            "test_end": iso,
        }

    test_start = last - timedelta(seconds=span * TEST_FRACTION)
    validation_start = test_start - timedelta(seconds=span * VALIDATION_FRACTION)
    return {
        "train_start": to_iso(first) or "",
        "train_end": to_iso(validation_start) or "",
        "validation_start": to_iso(validation_start) or "",
        "validation_end": to_iso(test_start) or "",
        "test_start": to_iso(test_start) or "",
        "test_end": to_iso(last) or "",
    }


def _split_rows(
    trades: Sequence[Trade], splits: dict[str, str]
) -> dict[str, list[Trade]]:
    """Assign each trade to exactly one chronological window.

    A trade belongs to a split only when **both** its signal and its exit fall
    inside the window. A position opened at 10:00 and closed at 12:00 is not a
    validation result when validation ends at 11:00: its outcome was decided by
    bars the window must not see (audit P12). Such a trade lands in the window
    that contains its exit, and if no window contains it, it is reported nowhere
    rather than counted with a partial outcome.
    """
    bounds: dict[str, tuple[datetime | None, datetime | None]] = {
        SPLIT_TRAIN: (_parse_bound(splits["train_start"]), _parse_bound(splits["train_end"])),
        SPLIT_VALIDATION: (
            _parse_bound(splits["validation_start"]),
            _parse_bound(splits["validation_end"]),
        ),
        SPLIT_TEST: (_parse_bound(splits["test_start"]), _parse_bound(splits["test_end"])),
    }
    grouped: dict[str, list[Trade]] = {name: [] for name in bounds}
    for trade in trades:
        signal_at = _parse_bound(trade.signal_ts)
        exit_at = _parse_bound(trade.exit_ts)
        if signal_at is None:
            continue
        for name, (lower, upper) in bounds.items():
            if lower is not None and signal_at < lower:
                continue
            if upper is not None and signal_at > upper:
                continue
            if upper is not None and exit_at is not None and exit_at > upper:
                # The trade was still open at the window boundary.
                continue
            grouped[name].append(trade)
            break
    return grouped


def _evaluate_instrument(
    data: InstrumentData,
    *,
    request: ScreenerRequest,
    splits: dict[str, str],
    factor_params: FactorParams,
    trade_params: StrategyParams,
    lot_size: int,
) -> dict[str, Any] | None:
    """Evaluate all strategies/horizons; return the best-scoring rule record."""
    frame = data.bars
    if frame.height < trade_params.min_ready_bars + 2:
        return None

    factor_frame = compute_factors(frame, factor_params)

    params = StrategyParams(
        commission_bps=trade_params.commission_bps,
        slippage_bps=trade_params.slippage_bps,
        commission_buy_bps=trade_params.commission_buy_bps,
        commission_sell_bps=trade_params.commission_sell_bps,
        slippage_buy_bps=trade_params.slippage_buy_bps,
        slippage_sell_bps=trade_params.slippage_sell_bps,
        fee_profile_id=trade_params.fee_profile_id,
        fee_profile_version=trade_params.fee_profile_version,
        fee_profile_status=trade_params.fee_profile_status,
        max_participation=trade_params.max_participation,
        stop_atr_mult=trade_params.stop_atr_mult,
        take_atr_mult=trade_params.take_atr_mult,
        lot_size=lot_size,
        capital=trade_params.capital,
        capital_fraction=trade_params.capital_fraction,
        allow_short=trade_params.allow_short,
        breakout_buffer_bps=trade_params.breakout_buffer_bps,
        momentum_min_roc=trade_params.momentum_min_roc,
        zscore_threshold=trade_params.zscore_threshold,
        vwap_dev_threshold=trade_params.vwap_dev_threshold,
        atr_pct_max=trade_params.atr_pct_max,
        min_ready_bars=trade_params.min_ready_bars,
        min_relative_volume=trade_params.min_relative_volume,
        min_efficiency_ratio=trade_params.min_efficiency_ratio,
        min_bb_pct_b=trade_params.min_bb_pct_b,
        max_bb_width=trade_params.max_bb_width,
        min_channel_position=trade_params.min_channel_position,
        rsi_long_max=trade_params.rsi_long_max,
        rsi_short_min=trade_params.rsi_short_min,
        opening_range_bars=trade_params.opening_range_bars,
        session_close_buffer_min=(
            trade_params.session_close_buffer_min
            if request.mode != "intraday"
            else max(trade_params.session_close_buffer_min, 15)
        ),
        force_session_close=bool(
            request.force_session_close and request.mode == "intraday"
        ),
    )

    # Внутридневной режим проверяет одно правило на сетке удержаний, но каждое
    # правило допускается к отбору только по своей нижней границе edge.
    strategies = request.strategies or STRATEGY_NAMES
    horizon_metrics: dict[str, Any] = {}
    horizon_table: dict[str, Any] = {}
    best: dict[str, Any] | None = None
    best_key: tuple[float, float] | None = None

    for strategy in strategies:
        enriched = compute_signal(
            factor_frame, strategy, params, factor_params=factor_params
        )
        if not bool(enriched.get_column("signal").ne(0).any()):
            continue
        series = prepare_signal_series(enriched)
        per_strategy: dict[str, Any] = {}
        for horizon in request.horizons:
            trades = simulate_from_series(
                series,
                strategy,  # type: ignore[arg-type]
                horizon,
                params,
                interval_min=request.interval_min,
                instrument_id=data.instrument_id,
            )
            if not trades:
                per_strategy[str(horizon)] = {"trade_count": 0}
                continue
            buckets = _split_rows(trades, splits)
            validation_trades = buckets[SPLIT_VALIDATION]
            validation_metrics = _metrics(validation_trades)
            per_strategy[str(horizon)] = {
                "trade_count": validation_metrics["trade_count"],
                "net_expectancy": validation_metrics["net_expectancy"],
                "win_rate": validation_metrics["win_rate"],
                "max_drawdown": validation_metrics["max_drawdown"],
                "mean_bars_held": validation_metrics["mean_bars_held"],
            }
            horizon_metrics[f"{strategy}:{horizon}"] = {
                "trade_count": validation_metrics["trade_count"],
                "net_expectancy": validation_metrics["net_expectancy"],
            }
            if validation_metrics["trade_count"] == 0:
                continue
            # Rank the candidates by the *lower* bound of their session-blocked
            # edge, not by the point estimate: the best of four strategies on
            # validation is a selection on the statistic being reported, and a
            # lucky variant currently wins the race and then loses on the test
            # tail (screener run of 17.12.2026).
            edge = assess_edge(
                validation_trades,
                cost_bps=(
                    trade_params.commission_bps
                    + trade_params.slippage_bps
                    + (trade_params.commission_sell_bps
                       if trade_params.commission_sell_bps is not None
                       else trade_params.commission_bps)
                    + (trade_params.slippage_sell_bps
                       if trade_params.slippage_sell_bps is not None
                       else trade_params.slippage_bps)
                ),
                buffer_bps=float(request.edge_buffer_bps or 0),
                seed=EDGE_SEED,
                min_blocks=int(request.min_edge_blocks or MIN_BLOCKS),
            )
            validation_metrics["edge"] = edge.to_dict()
            score_key = (
                edge.lower_bound_bps
                if edge.lower_bound_bps is not None
                else validation_metrics["net_expectancy"] * 10_000.0
                - EDGE_INSUFFICIENT_PENALTY,
            )
            key = (float(score_key[0]), -abs(validation_metrics["max_drawdown"]))
            if best_key is None or key > best_key:
                best_key = key
                best = {
                    "strategy": strategy,
                    "horizon_min": horizon,
                    "trades": trades,
                    "buckets": buckets,
                    "validation": validation_metrics,
                }
        horizon_table[strategy] = per_strategy

    if best is None:
        return None

    buckets = best["buckets"]
    train_metrics = _metrics(buckets[SPLIT_TRAIN])
    validation_metrics = best["validation"]
    test_metrics = _metrics(buckets[SPLIT_TEST])
    all_metrics = _metrics(best["trades"])

    return {
        "instrument_id": data.instrument_id,
        "secid": data.secid,
        "short_name": data.short_name,
        "strategy": best["strategy"],
        "horizon_min": best["horizon_min"],
        "horizons": horizon_metrics,
        # Матрица «правило × удержание» для отчёта: по каждой паре — число
        # сделок, expectancy, доля прибыльных, просадка. Пары, где сделок не
        # было, остаются с trade_count = 0, а не выпадают из таблицы.
        "horizon_table": horizon_table,
        "mode": request.mode,
        # Market liquidity of the instrument, so the liquidity component cannot be
        # fed by the strategy's own traded notional (audit §5 «ликвидность»).
        "market_turnover": _mean_turnover(frame),
        "bar_count": int(frame.height),
        "train": train_metrics,
        "validation": validation_metrics,
        "test": test_metrics,
        "overall": all_metrics,
        # The verdict on whether this instrument may be admitted at all, from
        # independent session blocks rather than a point estimate.
        "edge": validation_metrics.get("edge")
        or assess_edge(
            buckets[SPLIT_VALIDATION],
            cost_bps=(
                trade_params.commission_bps
                + trade_params.slippage_bps
                + (trade_params.commission_sell_bps
                   if trade_params.commission_sell_bps is not None
                   else trade_params.commission_bps)
                + (trade_params.slippage_sell_bps
                   if trade_params.slippage_sell_bps is not None
                   else trade_params.slippage_bps)
            ),
            buffer_bps=float(request.edge_buffer_bps or 0),
            seed=EDGE_SEED,
            min_blocks=int(request.min_edge_blocks or MIN_BLOCKS),
        ).to_dict(),
        "freshness": {
            "bars": frame.height,
            "last_ts": _last_timestamp(frame),
            "last_available_at": _last_available(frame),
            "interval_min": request.interval_min,
        },
    }


def _aggregate_horizon_tables(
    per_instrument: Sequence[dict[str, Any]],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Свести матрицы «правило × удержание» по всем кандидатам прогона.

    Каждый кандидат оценивает свою пару «правило × удержание» на validation.
    Прогону нужен общий вид: какое удержание работает по набору в целом. Сводим
    **средневзвешенно по числу сделок**, а не простым средним — иначе бумага с
    двумя сделками весила бы столько же, сколько с двумя тысячами. Пары без
    сделок остаются в таблице с нулём: «на этом удержании правило молчало» — это
    результат, который не должен исчезать.
    """
    totals: dict[str, dict[str, dict[str, float]]] = {}
    for item in per_instrument:
        table = item.get("horizon_table")
        if not isinstance(table, dict):
            continue
        for strategy, per_horizon in table.items():
            if not isinstance(per_horizon, dict):
                continue
            for minutes, metrics in per_horizon.items():
                if not isinstance(metrics, dict):
                    continue
                trades = int(metrics.get("trade_count") or 0)
                slot = totals.setdefault(strategy, {}).setdefault(
                    str(minutes),
                    {"trades": 0.0, "net_weighted": 0.0, "positive_windows": 0.0, "bars": 0.0},
                )
                slot["trades"] += trades
                if trades:
                    slot["net_weighted"] += float(metrics.get("net_expectancy") or 0.0) * trades
                    slot["positive_windows"] += float(
                        metrics.get("share_positive_windows") or 0.0
                    ) * trades
                    slot["bars"] += float(metrics.get("mean_bars_held") or 0.0) * trades
    result: dict[str, dict[str, dict[str, Any]]] = {}
    for strategy, per_horizon in totals.items():
        result[strategy] = {}
        for minutes, slot in per_horizon.items():
            trades = int(round(slot["trades"]))
            result[strategy][minutes] = {
                "trade_count": trades,
                "net_expectancy": (
                    round(slot["net_weighted"] / trades, 10) if trades else 0.0
                ),
                "share_positive_windows": (
                    round(slot["positive_windows"] / trades, 6) if trades else 0.0
                ),
                "mean_bars_held": (round(slot["bars"] / trades, 4) if trades else 0.0),
            }
    return result


def _metrics(trades: Sequence[Trade]) -> dict[str, Any]:
    """Per-split metrics: expectancy, median return, stability, drawdown, turnover."""
    count = len(trades)
    if count == 0:
        return {
            "trade_count": 0,
            "net_expectancy": 0.0,
            "median_trade_return": 0.0,
            "share_positive_windows": 0.0,
            "max_drawdown": 0.0,
            "turnover": 0.0,
            "uncertainty": None,
            "liquidity": 0.0,
            "win_rate": 0.0,
            "gross_expectancy": 0.0,
            "total_cost_bps": 0.0,
            "mean_bars_held": 0.0,
            "windows": [],
        }

    returns = [trade.net_return for trade in trades]
    ordered = sorted(returns)
    mean = sum(returns) / count
    median = ordered[count // 2] if count % 2 else 0.5 * (ordered[count // 2 - 1] + ordered[count // 2])
    variance = sum((value - mean) ** 2 for value in returns) / count
    stdev = math.sqrt(variance)
    # Standard error of the mean. With one observation the uncertainty is
    # *unknown*, not zero: the audit found a single trade presented as maximally
    # certain because count == 1 was hard-coded to 0.0. ``None`` means "cannot be
    # estimated" and every consumer prints «—» instead of a confident number.
    uncertainty = stdev / math.sqrt(count) if count > 1 else None

    windows = _window_returns(trades)
    positive = sum(1 for value in windows if value > 0)
    # The curve starts at 1.0 (capital *before* the first trade). Starting the
    # peak at the first post-trade value hid a loss on the opening trade, so the
    # reported drawdown was smaller than the money actually lost.
    equity_curve: list[float] = [1.0]
    equity = 1.0
    for value in returns:
        equity *= 1.0 + value
        equity_curve.append(equity)
    drawdown = _max_drawdown(equity_curve)

    notional_total = sum(trade.notional for trade in trades)
    return {
        "trade_count": count,
        "net_expectancy": mean,
        "median_trade_return": median,
        "share_positive_windows": (positive / len(windows)) if windows else 0.0,
        "max_drawdown": drawdown,
        "turnover": notional_total,
        "uncertainty": uncertainty,
        "liquidity": notional_total / count,
        "win_rate": sum(1 for value in returns if value > 0) / count,
        "gross_expectancy": sum(trade.gross_return for trade in trades) / count,
        "total_cost_bps": sum(
            (trade.gross_return - trade.net_return) * 10_000.0 for trade in trades
        )
        / count,
        "mean_bars_held": sum(trade.bars_held for trade in trades) / count,
        "windows": windows,
    }


def _window_returns(trades: Sequence[Trade]) -> list[float]:
    """Group trades by signal date; one value per trading window."""
    grouped: dict[str, list[float]] = {}
    for trade in trades:
        grouped.setdefault(trade.signal_ts[:10], []).append(trade.net_return)
    return [sum(values) / len(values) for _, values in sorted(grouped.items())]


def _max_drawdown(equity_curve: Sequence[float]) -> float:
    if not equity_curve:
        return 0.0
    # The initial capital is the starting peak, so an opening loss counts.
    peak = equity_curve[0]
    worst = 0.0
    for value in equity_curve:
        peak = max(peak, value)
        if peak > 0:
            worst = max(worst, 1.0 - value / peak)
    return worst


def _run_warnings(
    *,
    tradable: Sequence[InstrumentData],
    excluded: Sequence[ExclusionRecord],
    splits: dict[str, str],
) -> list[str]:
    warnings = [
        "Исторический состав рынка недоступен: результаты содержат survivorship bias",
        "Метрики test-периода показаны после фиксации правил и не участвуют в отборе",
    ]
    if len(tradable) < 5:
        warnings.append("Слишком мало торгуемых инструментов: ранжирование нестабильно")
    train_span = _parse_bound(splits["train_start"]), _parse_bound(splits["train_end"])
    if train_span[0] and train_span[1] and (train_span[1] - train_span[0]).days < 3:
        warnings.append("Короткое train-окно: веса могут быть подобраны на шуме")
    if excluded:
        warnings.append(f"Исключено инструментов: {len(excluded)} (см. поле excluded)")
    return warnings


def _min_trades_for(request: ScreenerRequest) -> int:
    """Preset-level minimum trade count for a *valid* score (spec: preset param)."""
    if request.preset == "volatile":
        return 3
    if request.preset == "liquid":
        return 8
    return 5


def _parse_horizon_days(raw_days: Any, raw_horizon_days: Any) -> tuple[int, ...]:
    """Validate horizon values expressed in trading days."""
    allowed = set(SCREENER_HORIZON_DAYS)
    raw_items: list[Any]
    field_name = "horizons_days"
    if raw_days is not None:
        if not isinstance(raw_days, (list, tuple)):
            raise ValidationError(
                "horizons_days must be a list of trading days",
                code="invalid_horizons",
                field_errors=[_fe("horizons_days", "ожидался список горизонтов в днях")],
            )
        raw_items = list(raw_days)
        if raw_horizon_days is not None:
            raw_items.append(raw_horizon_days)
    else:
        field_name = "horizon_days"
        raw_items = [raw_horizon_days]
    values: list[int] = []
    for item in raw_items:
        try:
            days = int(item)
        except (TypeError, ValueError):
            continue
        if days in allowed:
            values.append(days)
        else:
            raise ValidationError(
                f"unsupported horizon days: {item!r}",
                code="invalid_horizons",
                field_errors=[
                    _fe(
                        field_name,
                        f"допустимо дней: {list(SCREENER_HORIZON_DAYS)}",
                        "unsupported",
                    )
                ],
            )
    if not values:
        return (DEFAULT_SCREENER_HORIZON_DAYS,)
    return tuple(sorted(set(values)))


def _minutes_to_days(minutes: Any) -> int | None:
    """Whole trading days represented by a legacy minute horizon, if any."""
    try:
        value = int(minutes)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    if value % TRADING_MINUTES_PER_DAY == 0:
        return value // TRADING_MINUTES_PER_DAY
    return None


def _parse_intraday_horizons(raw: Any) -> tuple[int, ...]:
    """Горизонты удержания внутри дня: минуты от 15 до 360.

    Разрешены не только узлы фиксированной сетки (15, 30, …, 360): пользователь
    может попросить, например, 100 минут. Ограничение — диапазон и кратность
    шагу бара, чтобы горизонт был исполнимым.
    """
    if not raw:
        return INTRADAY_HORIZONS
    if not isinstance(raw, (list, tuple)):
        raw = [raw]
    values: list[int] = []
    for item in raw:
        try:
            minutes = int(item)
        except (TypeError, ValueError):
            continue
        if minutes <= 0:
            continue
        values.append(minutes)
    if not values:
        return INTRADAY_HORIZONS
    unsupported = [
        value
        for value in values
        if value < MIN_INTRADAY_HORIZON_MIN or value > MAX_INTRADAY_HORIZON_MIN
    ]
    if unsupported:
        raise ValidationError(
            f"horizons out of range: {unsupported}",
            code="invalid_horizons",
            field_errors=[
                _fe(
                    "horizons_min",
                    f"допустимо {MIN_INTRADAY_HORIZON_MIN}–{MAX_INTRADAY_HORIZON_MIN} минут",
                    "out_of_range",
                )
            ],
        )
    return tuple(sorted(set(values)))


def _parse_horizons(raw: Any) -> tuple[int, ...]:
    if not raw:
        return SCREENER_HORIZONS
    if not isinstance(raw, (list, tuple)):
        raise ValidationError(
            "horizons must be a list of minutes",
            code="invalid_horizons",
            field_errors=[_fe("horizons", "ожидался список горизонтов в минутах")],
        )
    values: list[int] = []
    for item in raw:
        try:
            minutes = int(item)
        except (TypeError, ValueError):
            continue
        if minutes > 0:
            values.append(minutes)
    if not values:
        return SCREENER_HORIZONS
    allowed = set(SCREENER_HORIZONS)
    unsupported = [value for value in values if value not in allowed]
    if unsupported:
        raise ValidationError(
            f"unsupported horizons: {unsupported}",
            code="invalid_horizons",
            field_errors=[_fe("horizons", f"допустимо: {list(SCREENER_HORIZONS)}", "unsupported")],
        )
    return tuple(sorted(set(values)))


def _empty_payload(
    *,
    request: ScreenerRequest,
    run_id: str,
    message: str,
    warning: str,
    excluded: Sequence[ExclusionRecord] = (),
) -> dict[str, Any]:
    """A run that produced no selection, with the *same* summary contract.

    Every path out of :func:`execute_screener` must carry the survivorship
    disclaimer and the "test split not used for fitting" statement, otherwise a
    consumer that checks those flags would see them disappear exactly on the runs
    where the screener refused to decide.
    """
    return {
        "run_id": run_id,
        "status": "empty",
        "as_of": request.as_of_iso,
        "preset": request.preset,
        "interval_min": request.interval_min,
        "horizon_min": request.horizon_min,
        "positions": request.positions,
        "results": [],
        "selected": [],
        "excluded": [item.as_dict() for item in excluded],
        "summary": {
            "message": message,
            "universe_size": 0,
            "evaluated": 0,
            "excluded_count": len(excluded),
            "positions": 0,
            "candidates": request.candidates,
            "survivorship_bias": True,
            "survivorship_bias_reason": SURVIVORSHIP_REASON,
            "test_split_used_for_fit": False,
        },
        "survivorship_bias": True,
        "survivorship_bias_reason": SURVIVORSHIP_REASON,
        "universe_policy": "point-in-time по available_at; состав из текущего справочника",
        "warnings": [warning],
        "created_at": to_iso(utc_now()),
    }


def _request_payload(request: ScreenerRequest) -> dict[str, Any]:
    return {
        "interval_min": request.interval_min,
        "horizon_min": request.horizon_min,
        "horizon_days": request.horizon_days,
        "positions": request.positions,
        "candidates": request.candidates,
        "preset": request.preset,
        "lookback_days": request.lookback_days,
        "min_observations": request.min_observations,
        "max_gap_ratio": request.max_gap_ratio,
        "max_staleness_minutes": request.max_staleness_minutes,
        "capital": request.capital,
        "instrument_ids": request.instrument_ids,
        "universe": request.universe,
        "mode": request.mode,
        "force_session_close": request.force_session_close,
        "strategies": list(request.strategies),
        "horizons": list(request.horizons),
        "as_of": request.as_of,
        "fittable_splits": list(FITTABLE_SPLITS),
        "test_split_used_for_fit": False,
    }


def _parse_bound(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return from_iso(str(value))
    except ValueError:
        return None


def _last_timestamp(frame: pl.DataFrame) -> str | None:
    if frame.height == 0:
        return None
    return to_iso(frame.get_column("ts").max())  # type: ignore[arg-type]


def _last_available(frame: pl.DataFrame) -> str | None:
    if frame.height == 0:
        return None
    return to_iso(frame.get_column("available_at").max())  # type: ignore[arg-type]


def _median_float(values: Sequence[float]) -> float:
    ordered = sorted(values)
    count = len(ordered)
    if count == 0:
        return 0.0
    middle = count // 2
    return ordered[middle] if count % 2 else 0.5 * (ordered[middle - 1] + ordered[middle])


def _safe_float(value: Any) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def load_run(models_db: Database | None = None, run_id: str = "") -> dict[str, Any] | None:
    """Read one persisted screener run (used by the router)."""
    db = models_db or get_databases().models
    row = db.query_one("SELECT * FROM screener_runs WHERE run_id=?", (run_id,))
    return _serialize_run(row) if row is not None else None


def list_runs(
    models_db: Database | None = None, *, limit: int = 50, offset: int = 0
) -> tuple[list[dict[str, Any]], int]:
    db = models_db or get_databases().models
    total = int(db.scalar("SELECT COUNT(*) FROM screener_runs") or 0)
    rows = db.query_all(
        "SELECT * FROM screener_runs ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )
    return [_serialize_run(row, light=True) for row in rows], total


_LIGHT_RESULT_FIELDS: tuple[str, ...] = (
    "instrument_id",
    "secid",
    "short_name",
    "score",
    "rank",
    "score_components",
    "selection_reason",
    "horizon_min",
    "horizon_days",
    "strategy",
    "net_expectancy",
    "median_trade_return",
    "share_positive_windows",
    "max_drawdown",
    "turnover",
    "trade_count",
    "uncertainty",
    "liquidity",
    "freshness",
)


def _strip_windows(item: dict[str, Any]) -> dict[str, Any]:
    """Drop per-window arrays from split metrics (not used by the SPA)."""
    cleaned = dict(item)
    for split in ("train", "validation", "test"):
        metrics = cleaned.get(split)
        if isinstance(metrics, dict):
            cleaned[split] = {key: value for key, value in metrics.items() if key != "windows"}
    return cleaned


def _serialize_run(row: Any, *, light: bool = False) -> dict[str, Any]:
    data = dict(row)
    for field_name, fallback in (
        ("params", {}),
        ("results", []),
        ("excluded", []),
        ("summary", {}),
        ("horizon_table", {}),
    ):
        raw = data.get(field_name)
        try:
            data[field_name] = json.loads(raw) if raw else fallback
        except (json.JSONDecodeError, TypeError):
            data[field_name] = fallback

    results = [item for item in data["results"] if isinstance(item, dict)]
    if light:
        results = [
            {key: item[key] for key in _LIGHT_RESULT_FIELDS if key in item}
            for item in results
        ]
        data["excluded"] = []
    else:
        results = [_strip_windows(item) for item in results]
    data["results"] = results
    selected_limit = int(data.get("positions") or 0)
    data["selected"] = results[:selected_limit] if selected_limit > 0 else results

    # A run is *always* survivorship-biased: the ISS catalog is current-only, so
    # the historical index membership cannot be reconstructed. This is a
    # property of the data source, not of the individual run, hence the constant.
    summary = data["summary"] if isinstance(data["summary"], dict) else {}
    data["survivorship_bias"] = True
    data["survivorship_bias_reason"] = summary.get("survivorship_bias_reason") or (
        "ISS не предоставляет архивный состав индексов и режимов торгов: вселенная "
        "строится из текущего справочника (survivorship bias)"
    )
    params = data["params"] if isinstance(data["params"], dict) else {}
    data["test_split_used_for_fit"] = bool(
        summary.get("test_split_used_for_fit", params.get("test_split_used_for_fit", False))
    )
    return data


def session_label(moment: datetime) -> str:
    """Moscow session label, used in run summaries."""
    from ..market.resample import session_of

    return session_of(moment.astimezone(MSK))


def _verify_factors_causal(frame: pl.DataFrame, factor_params: FactorParams) -> bool:
    """True when truncating future bars leaves past factor values unchanged."""
    candidate = frame.head(min(frame.height, 400))
    if candidate.height < 4:
        return True
    try:
        assert_factors_causal(candidate, factor_params, probes=2)
    except AssertionError:
        return False
    return True


def _fe(field: str, message: str, code: str = "invalid") -> FieldError:
    """Build one ``FieldError`` (keeps validation blocks readable)."""
    return FieldError(field=field, message=message, code=code)


__all__ = [
    "DEFAULT_LOOKBACK_DAYS",
    "DEFAULT_MIN_OBSERVATIONS",
    "DEFAULT_SCREENER_HORIZON_DAYS",
    "SCREENER_HORIZONS",
    "SCREENER_HORIZON_DAYS",
    "SCREENER_PRESETS",
    "TRADING_MINUTES_PER_DAY",
    "ExclusionRecord",
    "InstrumentData",
    "ScreenerRequest",
    "execute_screener",
    "list_runs",
    "load_run",
    "queued_run_row",
    "run_screener",
    "session_label",
]
