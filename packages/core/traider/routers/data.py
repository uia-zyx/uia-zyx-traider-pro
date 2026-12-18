"""Dataset read router: instruments, bars, coverage.

Paths (spec §15/§16)::

    GET /api/datasets/{manifest_id}/instruments
    GET /api/datasets/{manifest_id}/bars
    GET /api/datasets/{manifest_id}/coverage

The catalog of datasets itself (create/manifest/quality) belongs to other
modules; this router only *reads* ``dataset_manifests`` and the Parquet store.

Causality rule: when ``cutoff`` is given every returned bar satisfies
``available_at <= cutoff``. That filter is applied by
:meth:`traider.datastore.BarStore.read_bars`, so it cannot be forgotten here.
"""

from __future__ import annotations

import contextlib
from threading import Lock
import json
from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Query
from ..config import get_settings
from ..datastore import BarStore, CoverageAnalyzer
from ..db import Database, get_databases
from ..dto import ApiModel
from ..errors import FieldError, NotFoundError, ValidationError
from ..timeutil import from_iso, to_iso, utc_now

router = APIRouter(prefix="/api/datasets", tags=["datasets"])

#: Hard cap for one bars page; larger requests must paginate.
MAX_BAR_LIMIT = 5000
DEFAULT_BAR_LIMIT = 1000

_BAR_FIELDS = ("ts", "available_at", "open", "high", "low", "close", "volume", "value", "revision")


class DatasetInstrumentDto(ApiModel):
    instrument_id: str
    secid: str = ""
    short_name: str = ""
    board: str = ""
    lot_size: int = 1
    currency: str = "RUB"
    trading_status: str = "unknown"
    bars: int = 0
    first_ts: str | None = None
    last_ts: str | None = None


class DatasetInstrumentsDto(ApiModel):
    manifest_id: str
    interval_min: int
    items: list[DatasetInstrumentDto]
    next_cursor: str | None = None
    total: int
    source: str = "parquet"


class BarDto(ApiModel):
    ts: str
    available_at: str
    open: str
    high: str
    low: str
    close: str
    volume: str
    value: str
    revision: int = 1


class DatasetBarsDto(ApiModel):
    manifest_id: str
    instrument_id: str
    interval_min: int
    items: list[BarDto]
    next_cursor: str | None = None
    returned: int
    total: int | None = None
    cutoff: str | None = None
    cutoff_applied: bool
    start: str | None = None
    end: str | None = None
    message: str = ""


class DatasetCoverageDto(ApiModel):
    manifest_id: str
    interval_min: int
    partitions: int
    instruments: int
    bars: int
    first_ts: str | None = None
    last_ts: str | None = None
    bytes: int
    coverage_rows: int
    gap_days: int
    unavailable_reason: str | None = None
    manifest_coverage: dict[str, Any] = {}


class IndicatorSeriesDto(ApiModel):
    """Один индикатор в окне графика."""

    indicator_id: str
    label: str
    panel: str
    units: str
    bands: list[float] = []
    values: list[float | None]


class DatasetIndicatorsDto(ApiModel):
    """Индикаторы для терминала: те же формулы, что в скринере и ресёрче."""

    manifest_id: str
    instrument_id: str
    interval_min: int
    impl_version: str
    warmup: int
    ts: list[str]
    series: list[IndicatorSeriesDto]
    requested: list[str]
    skipped: list[str] = []
    message: str = ""


@router.get(
    "/{manifest_id}/instruments",
    response_model=DatasetInstrumentsDto,
    summary="Инструменты датасета",
    responses={404: {"description": "Датасет не найден"}},
)
def dataset_instruments(
    manifest_id: str,
    limit: int = Query(default=100, ge=1, le=1000, description="Размер страницы"),
    cursor: str | None = Query(default=None, description="Курсор следующей страницы"),
) -> DatasetInstrumentsDto:
    manifest = _load_manifest(manifest_id)
    interval_min = int(manifest["interval_min"])
    store = BarStore(get_settings().parquet_root)
    market_db = get_databases().market

    declared = _manifest_instrument_ids(manifest)
    derived = _indexed_instruments(store, market_db, interval_min, declared)
    ordered_ids = declared or sorted(derived)
    missing_from_store = [instrument_id for instrument_id in ordered_ids if instrument_id not in derived]
    effective_ids = [instrument_id for instrument_id in ordered_ids if instrument_id in derived]

    catalogue = _instrument_catalog(market_db, effective_ids)
    offset = _offset(cursor)
    page = effective_ids[offset : offset + limit]
    items: list[DatasetInstrumentDto] = []
    for instrument_id in page:
        stats = derived.get(instrument_id, {})
        meta = catalogue.get(instrument_id, {})
        items.append(
            DatasetInstrumentDto(
                instrument_id=instrument_id,
                secid=str(meta.get("secid", "")),
                short_name=str(meta.get("short_name", "")),
                board=str(meta.get("board", "")),
                lot_size=int(meta.get("lot_size", 1) or 1),
                currency=str(meta.get("currency", "RUB") or "RUB"),
                trading_status=str(meta.get("trading_status", "unknown") or "unknown"),
                bars=int(stats.get("bars", 0)),
                first_ts=stats.get("first_ts"),
                last_ts=stats.get("last_ts"),
            )
        )
    total = len(effective_ids)
    next_cursor = str(offset + limit) if offset + limit < total else None
    return DatasetInstrumentsDto(
        manifest_id=manifest_id,
        interval_min=interval_min,
        items=items,
        next_cursor=next_cursor,
        total=total,
        source="parquet" if derived else "empty",
    )


@router.get(
    "/{manifest_id}/bars",
    response_model=DatasetBarsDto,
    summary="Бары датасета с фильтром причинности",
    responses={
        404: {"description": "Датасет не найден"},
        422: {"description": "Некорректный интервал или cutoff"},
    },
)
def dataset_bars(
    manifest_id: str,
    instrument_id: str = Query(description="Идентификатор инструмента"),
    interval_min: int | None = Query(default=None, ge=1, le=360),
    start: str | None = Query(default=None, description="Начало диапазона (ISO дата или timestamp)"),
    end: str | None = Query(default=None, description="Конец диапазона (ISO дата или timestamp)"),
    limit: int = Query(default=DEFAULT_BAR_LIMIT, ge=1, le=MAX_BAR_LIMIT),
    cursor: str | None = Query(default=None, description="Курсор следующей страницы"),
    cutoff: str | None = Query(default=None, description="Момент решения: available_at <= cutoff"),
    recent_only: bool = False,
    latest: bool = Query(
        default=False,
        description=(
            "Вернуть последние `limit` баров вместо первых. Графику нужны свежие "
            "данные: пагинация от начала истории показывала 2024 год."
        ),
    ),
) -> DatasetBarsDto:
    manifest = _load_manifest(manifest_id)
    effective_interval = int(interval_min or manifest["interval_min"])
    from ..market.resample import validate_interval

    validate_interval(effective_interval)

    cutoff_iso = _parse_cutoff(cutoff)
    start_day = _parse_day(start, field="start")
    end_day = _parse_day(end, field="end")
    if start_day and end_day and start_day > end_day:
        raise ValidationError(
            "start must not be after end",
            code="invalid_range",
            field_errors=[_fe("start", "начало позже конца")],
        )

    store = BarStore(get_settings().parquet_root)
    fast = recent_only and latest and not cursor and not cutoff_iso and not start_day and not end_day
    if fast:
        frame = store.read_recent(instrument_id, effective_interval, limit)
    else:
        frame = store.read_bars(
            instrument_id, effective_interval, start_day=start_day, end_day=end_day, cutoff=cutoff_iso
        )
    offset = _offset(cursor)
    message = ""
    if frame.height == 0:
        message = (
            "Для инструмента нет баров за выбранный период и интервал. "
            "Подготовьте историю: POST /api/v1/market/sync"
        )
        return DatasetBarsDto(
            manifest_id=manifest_id,
            instrument_id=instrument_id,
            interval_min=effective_interval,
            items=[],
            returned=0,
            total=0,
            cutoff=cutoff_iso,
            cutoff_applied=bool(cutoff_iso),
            start=start,
            end=end,
            message=message,
        )

    ordered = frame.sort("ts")
    total = ordered.height
    if latest and not cursor:
        # Хвост истории: «последние N баров» — то, что показывает график. Курсор
        # при этом не используется: у хвоста нет «следующей страницы» вперёд.
        start_index = max(0, total - limit)
        window = ordered.slice(start_index, limit)
        next_cursor = None
    else:
        window = ordered.slice(offset, limit)
        next_cursor = str(offset + limit) if offset + limit < total else None
    items = [_bar_dto(row) for row in window.iter_rows(named=True)]
    if cutoff_iso:
        message = f"Применён фильтр причинности: доступно не позже {cutoff_iso}"
    return DatasetBarsDto(
        manifest_id=manifest_id,
        instrument_id=instrument_id,
        interval_min=effective_interval,
        items=items,
        next_cursor=next_cursor,
        returned=len(items),
        total=None if fast else total,
        cutoff=cutoff_iso,
        cutoff_applied=bool(cutoff_iso),
        start=start,
        end=end,
        message=message,
    )


@router.get(
    "/{manifest_id}/indicators",
    response_model=DatasetIndicatorsDto,
    summary="Индикаторы по барам датасета",
    responses={
        404: {"description": "Датасет не найден"},
        422: {"description": "Некорректный интервал или неизвестный индикатор"},
    },
)
def dataset_indicators(
    manifest_id: str,
    instrument_id: str = Query(description="Идентификатор инструмента"),
    indicators: str = Query(
        default="ema_21,rsi_14,vwap_dev,atr_pct_14",
        description="Список индикаторов через запятую",
    ),
    interval_min: int | None = Query(default=None, ge=1, le=360),
    limit: int = Query(default=DEFAULT_BAR_LIMIT, ge=1, le=MAX_BAR_LIMIT),
    cutoff: str | None = Query(default=None, description="Момент решения: available_at <= cutoff"),
) -> DatasetIndicatorsDto:
    """Причинный расчёт индикаторов для окна графика.

    Терминал и скринер обязаны видеть одинаковые числа, поэтому индикаторы
    считаются одним модулем :mod:`traider.indicators`. Неизвестные идентификаторы
    не «молча игнорируются»: они попадают в ``skipped`` с сообщением, чтобы UI
    мог показать причину, а не пустой график.
    """
    from .. import indicators as I
    from ..market.resample import validate_interval

    manifest = _load_manifest(manifest_id)
    effective_interval = int(interval_min or manifest["interval_min"])
    validate_interval(effective_interval)
    cutoff_iso = _parse_cutoff(cutoff)

    requested_raw = [item.strip() for item in str(indicators or "").split(",") if item.strip()]
    requested: list[str] = []
    skipped: list[str] = []
    for indicator_id in requested_raw:
        try:
            I.indicator_spec(indicator_id)
        except ValidationError:
            skipped.append(indicator_id)
            continue
        if indicator_id not in requested:
            requested.append(indicator_id)
    if not requested:
        raise ValidationError(
            "не выбран ни один известный индикатор",
            code="no_indicators",
            field_errors=[_fe("indicators", f"пропущено: {skipped or 'пусто'}")],
        )

    store = BarStore(get_settings().parquet_root)
    frame = store.read_bars(
        instrument_id,
        effective_interval,
        cutoff=cutoff_iso,
    )
    warmup = I.warmup_of(requested)
    if frame.height == 0:
        return DatasetIndicatorsDto(
            manifest_id=manifest_id,
            instrument_id=instrument_id,
            interval_min=effective_interval,
            impl_version=I.INDICATORS_IMPL_VERSION,
            warmup=warmup,
            ts=[],
            series=[],
            requested=requested,
            skipped=skipped,
            message=(
                "Для инструмента нет баров за выбранный период и интервал. "
                "Подготовьте историю: POST /api/v1/market/sync"
            ),
        )

    # Считаем индикаторы на *всей* истории и только потом берём окно: если
    # обрезать до расчёта, первые бары окна попадут в прогрев и вернут null.
    computed = I.compute_indicators(frame.sort("ts"), requested, keep_context=True)
    window = computed.tail(limit)
    stamps = [
        to_iso(value) if hasattr(value, "isoformat") else str(value)
        for value in window["ts"].to_list()
    ]
    series: list[IndicatorSeriesDto] = []
    for indicator_id in requested:
        spec = I.indicator_spec(indicator_id)
        # Только окно, но посчитанное на полной истории: значения на левой
        # границе уже прогреты и совпадают с тем, что видит скринер.
        values = window[indicator_id].to_list()
        series.append(
            IndicatorSeriesDto(
                indicator_id=indicator_id,
                label=spec.label,
                panel=spec.panel,
                units=spec.units,
                bands=[float(value) for value in spec.bands],
                values=[
                    None if value is None else float(value) for value in values
                ],
            )
        )
    message = ""
    if skipped:
        message = f"Неизвестные индикаторы пропущены: {', '.join(skipped)}"
    if window.height <= warmup:
        note = (
            f"Окно {window.height} баров меньше прогрева {warmup}: "
            "часть значений пустая — запросите больше истории"
        )
        message = f"{message} {note}".strip()
    return DatasetIndicatorsDto(
        manifest_id=manifest_id,
        instrument_id=instrument_id,
        interval_min=effective_interval,
        impl_version=I.INDICATORS_IMPL_VERSION,
        warmup=warmup,
        ts=stamps,
        series=series,
        requested=requested,
        skipped=skipped,
        message=message,
    )


@router.get(
    "/{manifest_id}/coverage",
    response_model=DatasetCoverageDto,
    summary="Покрытие и пропуски датасета",
    responses={404: {"description": "Датасет не найден"}},
)
def dataset_coverage(manifest_id: str) -> DatasetCoverageDto:
    manifest = _load_manifest(manifest_id)
    interval_min = int(manifest["interval_min"])
    store = BarStore(get_settings().parquet_root)
    analyzer = CoverageAnalyzer(store)
    summary = analyzer.summary(interval_min=interval_min)
    market_db = get_databases().market

    coverage_rows = int(
        market_db.scalar(
            "SELECT COUNT(*) FROM bar_coverage WHERE interval_min=?", (interval_min,)
        )
        or 0
    )
    gap_days = int(
        market_db.scalar(
            "SELECT COUNT(*) FROM bar_coverage WHERE interval_min=? AND status='empty'",
            (interval_min,),
        )
        or 0
    )
    manifest_coverage = _json_field(manifest.get("coverage"), {})
    unavailable: str | None = None
    if summary["partitions"] == 0:
        unavailable = (
            "Партиции Parquet не найдены: история не загружена или интервал датасета "
            "ещё не подготовлен"
        )
    return DatasetCoverageDto(
        manifest_id=manifest_id,
        interval_min=interval_min,
        partitions=int(summary["partitions"]),
        instruments=int(summary["instruments"]),
        bars=int(summary["bars"]),
        first_ts=summary["first_ts"],
        last_ts=summary["last_ts"],
        bytes=int(summary["bytes"]),
        coverage_rows=coverage_rows,
        gap_days=gap_days,
        unavailable_reason=unavailable,
        manifest_coverage=manifest_coverage,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_manifest(manifest_id: str) -> dict[str, Any]:
    db = get_databases().models
    row = db.query_one("SELECT * FROM dataset_manifests WHERE manifest_id=?", (manifest_id,))
    if row is None:
        raise NotFoundError(
            f"датасет {manifest_id} не найден",
            code="dataset_not_found",
            details={"manifest_id": manifest_id},
        )
    return dict(row)


def _manifest_instrument_ids(manifest: dict[str, Any]) -> list[str]:
    payload = _json_field(manifest.get("instruments"), [])
    ids: list[str] = []
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, str):
                ids.append(item)
            elif isinstance(item, dict):
                identifier = item.get("instrument_id") or item.get("id")
                if isinstance(identifier, str):
                    ids.append(identifier)
    return [identifier for identifier in dict.fromkeys(ids) if identifier]


def _indexed_instruments(store, db, interval_min, declared):
    # Coverage is updated during market sync. Do not decode every historical
    # parquet partition to populate the instrument dropdown.
    records = db.query_all(
        "SELECT instrument_id, SUM(bar_count) bars, MIN(first_ts) first_ts, MAX(last_ts) last_ts "
        "FROM bar_coverage WHERE interval_min=? AND bar_count>0 GROUP BY instrument_id",
        (interval_min,),
    )
    base = store.root / "bars" / f"interval={interval_min}"
    allowed = set(declared) if declared else {p.name.split("=", 1)[1] for p in base.glob("instrument_id=*")}
    indexed = {r["instrument_id"]: dict(r) for r in records if r["instrument_id"] in allowed
               and (base / f"instrument_id={r['instrument_id']}").is_dir()}
    missing = allowed - indexed.keys()
    if missing:
        indexed.update(_instruments_from_store(store, interval_min, missing))
    return indexed


def _instruments_from_store(store: BarStore, interval_min: int, only: set[str] | None = None) -> dict[str, dict[str, Any]]:
    """Distinct instruments present in the store for this interval, with stats."""
    base = store.root / "bars" / f"interval={int(interval_min)}"
    result: dict[str, dict[str, Any]] = {}
    if not base.exists():
        return result
    for directory in sorted(base.glob("instrument_id=*")):
        instrument_id = directory.name.split("=", 1)[1]
        if only is not None and instrument_id not in only:
            continue
        partitions = sorted(directory.glob("date=*/part.parquet"))
        if not partitions:
            continue
        bars = 0
        first_ts: str | None = None
        last_ts: str | None = None
        import polars as pl

        for partition in partitions:
            with contextlib.suppress(Exception):
                frame = pl.read_parquet(partition, columns=["ts"]).get_column("ts")
                bars += frame.len()
                if frame.len():
                    local_min = frame.min()
                    local_max = frame.max()
                    if first_ts is None or (local_min is not None and local_min.isoformat() < first_ts):
                        first_ts = local_min.isoformat() if local_min is not None else first_ts
                    if last_ts is None or (local_max is not None and local_max.isoformat() > last_ts):
                        last_ts = local_max.isoformat() if local_max is not None else last_ts
        result[instrument_id] = {"bars": bars, "first_ts": first_ts, "last_ts": last_ts}
    return result


def _instrument_catalog(db: Database, instrument_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not instrument_ids:
        return {}
    placeholders = ",".join("?" for _ in instrument_ids)
    rows = db.query_all(
        "SELECT instrument_id, secid, short_name, board, lot_size, currency, trading_status"
        f" FROM instruments WHERE instrument_id IN ({placeholders})",  # noqa: S608 - placeholders only
        instrument_ids,
    )
    return {str(row["instrument_id"]): dict(row) for row in rows}


def _bar_dto(row: dict[str, Any]) -> BarDto:
    return BarDto(
        ts=_iso(row.get("ts")),
        available_at=_iso(row.get("available_at")),
        open=_price(row.get("open")),
        high=_price(row.get("high")),
        low=_price(row.get("low")),
        close=_price(row.get("close")),
        volume=_price(row.get("volume")),
        value=_price(row.get("value")),
        revision=int(row.get("revision") or 1),
    )


def _price(value: Any) -> str:
    if value is None:
        return "0"
    try:
        parsed = Decimal(repr(float(value)))
    except (TypeError, ValueError):
        return "0"
    if not parsed.is_finite():
        return "0"
    return format(parsed, "f")


def _iso(value: Any) -> str:
    if value is None:
        return ""
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        text = str(isoformat())
        if text.endswith("+00:00"):
            return text[:-6] + "Z"
        return text
    return str(value)


def _parse_cutoff(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        moment = from_iso(raw)
    except ValueError as exc:
        raise ValidationError(
            "cutoff must be an ISO-8601 UTC timestamp",
            code="invalid_cutoff",
            field_errors=[_fe("cutoff", "ожидался UTC ISO-8601")],
        ) from exc
    if moment > utc_now().replace(microsecond=0):
        raise ValidationError(
            "cutoff must not be in the future",
            code="invalid_cutoff",
            field_errors=[_fe("cutoff", "cutoff не может быть в будущем")],
        )
    return to_iso(moment)


def _parse_day(raw: str | None, *, field: str) -> date | None:
    if not raw:
        return None
    text = raw.strip()
    with contextlib.suppress(ValueError):
        return date.fromisoformat(text[:10])
    try:
        return from_iso(text).date()
    except ValueError as exc:
        raise ValidationError(
            f"{field} must be an ISO date or timestamp",
            code="invalid_date",
            field_errors=[_fe(field, "ожидалась дата YYYY-MM-DD")],
        ) from exc


def _json_field(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default


def _offset(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        value = int(cursor)
    except ValueError as exc:
        raise ValidationError(
            "invalid cursor",
            code="invalid_cursor",
            field_errors=[_fe("cursor", "некорректный курсор")],
        ) from exc
    if value < 0:
        raise ValidationError(
            "invalid cursor",
            code="invalid_cursor",
            field_errors=[_fe("cursor", "некорректный курсор")],
        )
    return value


def _fe(field: str, message: str, code: str = "invalid") -> FieldError:
    """Build one ``FieldError`` (keeps validation blocks readable)."""
    return FieldError(field=field, message=message, code=code)


__all__ = [
    "DEFAULT_BAR_LIMIT",
    "MAX_BAR_LIMIT",
    "BarDto",
    "DatasetBarsDto",
    "DatasetCoverageDto",
    "DatasetInstrumentDto",
    "router",
]


_comparison_lock = Lock()


@router.get("/{manifest_id}/intraday", summary="Сравнить два режима распределения на локальных свечах")
def intraday_report(
    manifest_id: str,
    instrument_id: list[str] = Query(min_length=1, max_length=30),
    minutes: int = Query(default=30, ge=5, le=360, multiple_of=5),
    target: float = Query(default=0.5, ge=0.5, le=5),
    stop: float = Query(default=0.4, ge=0.05, le=5),
    commission: float = Query(default=0.03, ge=0, le=1),
    slip: float = Query(default=0.02, ge=0, le=1),
    learned: bool = False,
    strategy: str | None = None,
    extended: bool = False,
) -> dict[str, Any]:
    import numpy as np

    from ..research.scalp import released_prefixes, signals, simulate
    from ..research.overlays import ENSEMBLES, MODELS
    method = strategy if strategy is not None else ("CatBoost" if learned else "rules")
    if method not in ("rules", *MODELS, *ENSEMBLES):
        raise ValidationError("Неизвестный метод",code="invalid_strategy")
    from ..timeutil import MSK

    manifest = _load_manifest(manifest_id)
    declared = _manifest_instrument_ids(manifest)
    if len(set(instrument_id)) != len(instrument_id) or (declared and not set(instrument_id).issubset(declared)):
        raise ValidationError("Проверьте состав портфеля", code="invalid_universe")
    catalogue = _instrument_catalog(get_databases().market, instrument_id)
    lots = [int(catalogue.get(key, {}).get("lot_size") or 0) for key in instrument_id]
    if min(lots) < 1:
        raise ValidationError("Неизвестен размер лота", code="missing_lot")
    store = BarStore(get_settings().parquet_root)
    now = utc_now()
    maps = []
    for key in instrument_id:
        rows: dict[Any, dict[int, Any]] = {}
        frame = store.read_bars(key, 5, cutoff=to_iso(now))
        for bar in frame.sort("ts").tail(6000).iter_rows(named=True):
            at = bar["ts"].astimezone(MSK)
            minute = at.hour * 60 + at.minute
            if 600 <= minute < 1080 and not minute % 5:
                rows.setdefault(at.date(), {})[minute] = bar
        maps.append(rows)
    sessions = []
    prefixes = []
    dates = []
    times = range(600, 1080, 5)
    for day in sorted(set.intersection(*(set(m) for m in maps))):
        if not all(all(t in m[day] for t in times) for m in maps):
            continue
        tape = [[m[day][t] for m in maps] for t in times]
        a = np.array([[[r[k] for k in ("open","high","low","close","volume")] for r in row] for row in tape], dtype=float)
        try:
            score = signals(a)
        except ValueError as exc:
            raise ValidationError("Некорректные свечи", code="invalid_ohlcv") from exc
        # A delayed bar may only generate an order after all its inputs are published.
        ready = [max(r["available_at"] for r in row) for row in tape]
        delayed = np.zeros_like(score)
        prefix = released_prefixes(ready, [row[0]["ts"] for row in tape])
        for i, count in enumerate(prefix):
            if count:
                delayed[i-1] = score[count-1]
        prefixes.append(prefix)
        sessions.append((a, delayed))
        dates.append(day.isoformat())
    if not sessions:
        raise ValidationError("Нет полных общих сессий с 10 до 18 МСК. Нужны пятиминутные свечи.", code="no_sessions")
    split = 0
    if method != "rules":
        from ..research.net_exit import net_sessions
        if len(sessions)<20:
            raise ValidationError("Для обучения нужны хотя бы 20 полных совместных сессий.", code="short_history")
        split = len(sessions)*2//3
        if not _comparison_lock.acquire(blocking=False):
            raise ValidationError("Дождитесь окончания предыдущего сравнения",code="comparison_busy")
        try:
            sessions = net_sessions([day for day,_ in sessions],split,minutes//5,target/100,
                                    stop/100,commission/100,slip/100,available=prefixes,strategy=method,extended=extended)
        except ImportError as exc:
            raise ValidationError("Установите зависимости выбранного метода.",code="missing_model") from exc
        except ValueError as exc:
            raise ValidationError("Недостаточно разных наблюдений для оценки выхода.",code="short_history") from exc
        finally:
            _comparison_lock.release()
    return {"strategy":method,"start":dates[split],"end":dates[-1],"train_days":split,"count":len(lots),"rows":[
        simulate(sessions,lots,minutes//5,target/100,stop/100,focus,commission/100,slip/100)
        for focus in (False,True)
    ]}


@router.get("/{manifest_id}/activity", summary="Сравнить активность всех бумаг набора за 21 бар")
def dataset_activity(manifest_id: str) -> dict[str, Any]:
    from datetime import timedelta

    from ..screener.activity import activity

    manifest = _load_manifest(manifest_id)
    interval = int(manifest["interval_min"])
    store = BarStore(get_settings().parquet_root)
    ids = _manifest_instrument_ids(manifest) or sorted(_instruments_from_store(store, interval))
    catalog = _instrument_catalog(get_databases().market, ids)
    now = utc_now()
    # Manifest bounds are bar starts. Publication is checked separately.
    end = from_iso(manifest["end_at"]) if manifest.get("end_at") else now
    start = from_iso(manifest["start_at"]) if manifest.get("start_at") else None
    tapes = {}
    for key in ids:
        frame = store.read_bars(key, interval, cutoff=to_iso(now))
        if frame.height:
            frame = frame.filter(frame["ts"] <= end)
        tapes[key] = {
            to_iso(row["ts"] + timedelta(minutes=interval)): [
                row[k] for k in ("open", "high", "low", "close", "volume")
            ]
            for row in frame.sort("ts").tail(21).iter_rows(named=True)
            if (not start or row["ts"] >= start) and row["ts"] + timedelta(minutes=interval) <= now
        }
    result = activity(tapes)
    for row in result["rows"]:
        row["ticker"] = catalog.get(row["instrument_id"], {}).get("secid") or row["instrument_id"]
    return {**result, "interval": interval}
