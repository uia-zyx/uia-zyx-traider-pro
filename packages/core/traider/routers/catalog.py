"""Catalog router: read-only discovery of everything the wizard can choose.

Paths::

    GET  /api/v1/catalog/datasets            -> dataset manifests
    GET  /api/v1/catalog/datasets/{id}       -> one manifest (alias of the above)
    GET  /api/v1/catalog/instruments         -> instruments seen in stored bars
    GET  /api/v1/catalog/universes           -> saved universes (light rows)
    GET  /api/v1/catalog/screener-runs       -> screener runs
    GET  /api/v1/catalog/risk-profiles       -> risk profiles
    GET  /api/v1/catalog/checkpoints         -> model checkpoints
    GET  /api/v1/providers                   -> data providers and their state
    GET  /api/datasets/{id}/manifest         -> full manifest payload
    GET  /api/datasets/{id}/quality          -> measured quality/coverage report
    POST /api/datasets                       -> CSV import (structured 501, never faked)

The CSV import is intentionally a **structured 501**: this build loads history
from the MOEX ISS provider, and silently accepting a CSV without a parser would
create manifests pointing at no data. The error states exactly that.
"""

from __future__ import annotations

import json
from typing import Any

import polars as pl
from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from ..config import get_settings
from ..datastore import BarStore
from ..db import get_databases
from ..dto import ApiModel, StrictRequest
from ..errors import FieldError, NotFoundError, NotImplementedFeatureError, ValidationError
from ..research.trainer import manifest_facts
from ..timeutil import to_iso, utc_now_iso

router = APIRouter(tags=["catalog"])


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


class ManifestDto(ApiModel):
    manifest_id: str
    name: str
    symbol: str
    source: str
    interval_min: int
    start_at: str | None = None
    end_at: str | None = None
    instruments: list[Any]
    bar_count: int
    content_hash: str
    availability: str
    quality: dict[str, Any]
    coverage: dict[str, Any]
    created_at: str
    updated_at: str


class ManifestListDto(ApiModel):
    items: list[ManifestDto]
    next_cursor: str | None = None
    total: int


class InstrumentRowDto(ApiModel):
    instrument_id: str
    bars: int
    first_ts: str | None = None
    last_ts: str | None = None
    interval_min: int


class InstrumentListDto(ApiModel):
    items: list[InstrumentRowDto]
    total: int


class UniverseRowDto(ApiModel):
    universe_id: str
    name: str
    as_of: str
    size: int
    k_candidates: int
    source_run_id: str | None = None
    content_hash: str
    created_at: str


class UniverseRowListDto(ApiModel):
    items: list[UniverseRowDto]
    next_cursor: str | None = None
    total: int


class ScreenerRunRowDto(ApiModel):
    run_id: str
    job_id: str | None = None
    status: str
    as_of: str
    preset: str
    horizon_min: int
    positions: int
    created_at: str
    finished_at: str | None = None


class ScreenerRunListDto(ApiModel):
    items: list[ScreenerRunRowDto]
    next_cursor: str | None = None
    total: int


class CheckpointRowDto(ApiModel):
    model_id: str
    name: str
    algorithm: str
    status: str
    checkpoint_kind: str
    dataset: str
    created_at: str
    updated_at: str


class CheckpointListDto(ApiModel):
    items: list[CheckpointRowDto]
    next_cursor: str | None = None
    total: int


class ProviderDto(ApiModel):
    provider_id: str
    name: str
    kind: str
    available: bool
    detail: str
    endpoints: list[str]
    notes: list[str]


class ProviderListDto(ApiModel):
    items: list[ProviderDto]
    total: int


class QualityDto(ApiModel):
    manifest_id: str
    dataset_hash: str
    instrument_count: int
    bar_count: int
    min_bars_per_instrument: int
    first_ts: str | None = None
    last_ts: str | None = None
    interval_min: int
    quality_ok: bool
    checks: list[dict[str, Any]]
    warnings: list[str]
    generated_at: str


class CsvImportRequest(StrictRequest):
    name: str
    csv: str | None = None
    path: str | None = None
    interval_min: int = 5
    source: str = "csv"


# ---------------------------------------------------------------------------
# Datasets
# ---------------------------------------------------------------------------


def _manifest_dto(row: Any) -> ManifestDto:
    data = dict(row)
    return ManifestDto(
        manifest_id=str(data["manifest_id"]),
        name=str(data.get("name") or ""),
        symbol=str(data.get("symbol") or ""),
        source=str(data.get("source") or ""),
        interval_min=int(data.get("interval_min") or 5),
        start_at=data.get("start_at"),
        end_at=data.get("end_at"),
        instruments=_json_list(data.get("instruments")),
        bar_count=int(data.get("bar_count") or 0),
        content_hash=str(data.get("content_hash") or ""),
        availability=str(data.get("availability") or "unverified"),
        quality=_json_dict(data.get("quality")),
        coverage=_json_dict(data.get("coverage")),
        created_at=str(data["created_at"]),
        updated_at=str(data["updated_at"]),
    )


@router.get(
    "/api/v1/catalog/datasets",
    response_model=ManifestListDto,
    summary="Наборы данных",
)
def dataset_catalog(
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None, description="Курсор следующей страницы"),
) -> ManifestListDto:
    offset = _offset(cursor)
    db = get_databases().models
    total = int(db.scalar("SELECT COUNT(*) FROM dataset_manifests") or 0)
    rows = db.query_all(
        "SELECT * FROM dataset_manifests ORDER BY created_at DESC, manifest_id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )
    items = [_manifest_dto(row) for row in rows]
    next_cursor = str(offset + limit) if offset + limit < total else None
    return ManifestListDto(items=items, next_cursor=next_cursor, total=total)


@router.get(
    "/api/datasets/{manifest_id}/manifest",
    response_model=ManifestDto,
    summary="Манифест набора данных",
    responses={404: {"description": "Набор не найден"}},
)
def dataset_manifest(manifest_id: str) -> ManifestDto:
    row = get_databases().models.query_one(
        "SELECT * FROM dataset_manifests WHERE manifest_id=?", (manifest_id,)
    )
    if row is None:
        raise NotFoundError(
            f"набор данных {manifest_id} не найден",
            code="dataset_not_found",
            details={"manifest_id": manifest_id},
        )
    return _manifest_dto(row)


@router.get(
    "/api/datasets/{manifest_id}/quality",
    response_model=QualityDto,
    summary="Измеренное качество набора данных",
    responses={404: {"description": "Набор не найден"}},
)
def dataset_quality(manifest_id: str) -> QualityDto:
    """Quality is measured from stored bars, never copied from the manifest blob."""
    store = BarStore()
    row = get_databases().models.query_one(
        "SELECT * FROM dataset_manifests WHERE manifest_id=?", (manifest_id,)
    )
    if row is None:
        raise NotFoundError(
            f"набор данных {manifest_id} не найден",
            code="dataset_not_found",
            details={"manifest_id": manifest_id},
        )
    manifest = dict(row)
    interval = int(manifest.get("interval_min") or 5)
    instruments = _instrument_ids(manifest)
    frames = [store.read_bars(identifier, interval) for identifier in instruments]
    frames = [frame for frame in frames if frame.height]
    checks: list[dict[str, Any]] = []
    warnings: list[str] = []
    if not frames:
        return QualityDto(
            manifest_id=manifest_id,
            dataset_hash=str(manifest.get("content_hash") or ""),
            instrument_count=0,
            bar_count=0,
            min_bars_per_instrument=0,
            interval_min=interval,
            quality_ok=False,
            checks=[{"name": "bars_present", "passed": False, "detail": "нет партиций баров"}],
            warnings=["В локальном хранилище нет баров для этого набора"],
            generated_at=utc_now_iso(),
        )
    frame = pl.concat(frames, how="vertical_relaxed")
    per_instrument = frame.group_by("instrument_id").agg(pl.len().alias("n")).sort("n")
    counts = per_instrument["n"].to_list()
    has_available = "available_at" in frame.columns
    missing_available = (
        int(frame["available_at"].null_count()) if has_available else int(frame.height)
    )
    null_close = int(frame["close"].null_count())
    non_positive = int((frame["close"] <= 0).sum()) if "close" in frame.columns else 0
    duplicate_ts = int(
        frame.group_by(["instrument_id", "ts"]).agg(pl.len().alias("n")).filter(pl.col("n") > 1).height
    )
    checks = [
        {
            "name": "bars_present",
            "passed": True,
            "detail": f"{frame.height} баров в {per_instrument.height} инструментах",
        },
        {
            "name": "available_at_present",
            "passed": has_available and missing_available == 0,
            "detail": f"пропусков available_at: {missing_available}",
        },
        {
            "name": "close_positive",
            "passed": null_close == 0 and non_positive == 0,
            "detail": f"null close: {null_close}, неположительных: {non_positive}",
        },
        {
            "name": "timestamps_unique",
            "passed": duplicate_ts == 0,
            "detail": f"дубликатов (instrument_id, ts): {duplicate_ts}",
        },
    ]
    if missing_available:
        warnings.append(
            "У части баров нет available_at: причинность таких данных проверить нельзя"
        )
    if duplicate_ts:
        warnings.append(f"Обнаружены дубликаты баров: {duplicate_ts}")
    if min(counts) < 120:
        warnings.append(
            f"Минимум по инструменту {min(counts)} баров: обучения может не хватить"
        )
    return QualityDto(
        manifest_id=manifest_id,
        dataset_hash=str(manifest.get("content_hash") or ""),
        instrument_count=int(per_instrument.height),
        bar_count=int(frame.height),
        min_bars_per_instrument=int(min(counts)),
        first_ts=to_iso(frame["ts"].min()),
        last_ts=to_iso(frame["ts"].max()),
        interval_min=interval,
        quality_ok=all(check["passed"] for check in checks),
        checks=checks,
        warnings=warnings,
        generated_at=utc_now_iso(),
    )


@router.get(
    "/api/v1/catalog/instruments",
    response_model=InstrumentListDto,
    summary="Инструменты в локальном хранилище баров",
)
def instrument_catalog(
    interval_min: int = Query(default=5, ge=1, le=1440),
    limit: int = Query(default=200, ge=1, le=1000),
) -> InstrumentListDto:
    """Group stored partitions by instrument to report real bar counts."""
    store = BarStore()
    partitions = store.list_partitions(interval_min=interval_min)
    if not partitions:
        return InstrumentListDto(items=[], total=0)
    frames = [pl.read_parquet(path) for path in partitions]
    frames = [frame for frame in frames if frame.height]
    if not frames:
        return InstrumentListDto(items=[], total=0)
    combined = pl.concat(frames, how="vertical_relaxed")
    grouped = (
        combined.group_by("instrument_id")
        .agg(
            pl.len().alias("bars"),
            pl.col("ts").min().alias("first_ts"),
            pl.col("ts").max().alias("last_ts"),
        )
        .sort("instrument_id")
        .head(limit)
    )
    items = [
        InstrumentRowDto(
            instrument_id=str(row["instrument_id"]),
            bars=int(row["bars"]),
            first_ts=to_iso(row["first_ts"]),
            last_ts=to_iso(row["last_ts"]),
            interval_min=interval_min,
        )
        for row in grouped.to_dicts()
    ]
    return InstrumentListDto(items=items, total=grouped.height)


# ---------------------------------------------------------------------------
# Universes / screener runs / checkpoints
# ---------------------------------------------------------------------------


@router.get(
    "/api/v1/catalog/universes",
    response_model=UniverseRowListDto,
    summary="Сохранённые наборы инструментов",
)
def universe_catalog(
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> UniverseRowListDto:
    offset = _offset(cursor)
    db = get_databases().models
    total = int(db.scalar("SELECT COUNT(*) FROM instrument_universes") or 0)
    rows = db.query_all(
        "SELECT * FROM instrument_universes ORDER BY created_at DESC, universe_id DESC"
        " LIMIT ? OFFSET ?",
        (limit, offset),
    )
    items = [
        UniverseRowDto(
            universe_id=str(row["universe_id"]),
            name=str(row["name"]),
            as_of=str(row["as_of"]),
            size=int(row["size"] or 0),
            k_candidates=int(row["k_candidates"] or 0),
            source_run_id=row["source_run_id"],
            content_hash=str(row["content_hash"] or ""),
            created_at=str(row["created_at"]),
        )
        for row in rows
    ]
    next_cursor = str(offset + limit) if offset + limit < total else None
    return UniverseRowListDto(items=items, next_cursor=next_cursor, total=total)


@router.get(
    "/api/v1/catalog/indicators",
    summary="Каталог технических индикаторов",
)
def indicator_catalog() -> dict[str, Any]:
    """Единый реестр индикаторов для терминала и скринера.

    Возвращает группы, параметры по умолчанию, прогрев и уровни панелей — UI
    строит панель настроек из этого ответа и не хардкодит список.
    """
    from ..indicators import catalog_payload

    return catalog_payload()


@router.get(
    "/api/v1/catalog/screener-runs",
    response_model=ScreenerRunListDto,
    summary="Запуски скринера",
)
def screener_run_catalog(
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> ScreenerRunListDto:
    offset = _offset(cursor)
    db = get_databases().models
    total = int(db.scalar("SELECT COUNT(*) FROM screener_runs") or 0)
    rows = db.query_all(
        "SELECT * FROM screener_runs ORDER BY created_at DESC, run_id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )
    items = [
        ScreenerRunRowDto(
            run_id=str(row["run_id"]),
            job_id=row["job_id"],
            status=str(row["status"]),
            as_of=str(row["as_of"]),
            preset=str(row["preset"]),
            horizon_min=int(row["horizon_min"] or 0),
            positions=int(row["positions"] or 0),
            created_at=str(row["created_at"]),
            finished_at=row["finished_at"],
        )
        for row in rows
    ]
    next_cursor = str(offset + limit) if offset + limit < total else None
    return ScreenerRunListDto(items=items, next_cursor=next_cursor, total=total)


@router.get(
    "/api/v1/catalog/checkpoints",
    response_model=CheckpointListDto,
    summary="Чекпойнты моделей",
)
def checkpoint_catalog(
    checkpoint_kind: str | None = Query(default=None, description="exact | warm_restart"),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> CheckpointListDto:
    offset = _offset(cursor)
    db = get_databases().models
    where = "WHERE checkpoint_kind=?" if checkpoint_kind else ""
    params: tuple[Any, ...] = (checkpoint_kind,) if checkpoint_kind else ()
    total = int(db.scalar(f"SELECT COUNT(*) FROM models {where}", params) or 0)
    rows = db.query_all(
        f"SELECT * FROM models {where} ORDER BY created_at DESC, model_id DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    items = [
        CheckpointRowDto(
            model_id=str(row["model_id"]),
            name=str(row["name"]),
            algorithm=str(row["algorithm"]),
            status=str(row["status"]),
            checkpoint_kind=str(row["checkpoint_kind"]),
            dataset=str(row["dataset"] or ""),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )
        for row in rows
    ]
    next_cursor = str(offset + limit) if offset + limit < total else None
    return CheckpointListDto(items=items, next_cursor=next_cursor, total=total)


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------


@router.get(
    "/api/v1/providers",
    response_model=ProviderListDto,
    summary="Источники данных и их состояние",
)
def provider_catalog() -> ProviderListDto:
    """Report provider availability honestly (MOEX ISS is the only real source)."""
    settings = get_settings()
    items = [
        ProviderDto(
            provider_id="moex-iss",
            name="MOEX ISS",
            kind="market_data",
            available=True,
            detail="Публичный ISS-интерфейс Московской биржи",
            endpoints=[
                "/api/v1/data/sync",
                "/api/v1/market/discovery",
                "/api/v1/market/sync",
            ],
            notes=[
                "Данные MOEX ISS доступны с задержкой; available_at учитывает это",
                f"Каталог данных: {settings.data_dir}",
            ],
        ),
        ProviderDto(
            provider_id="csv",
            name="CSV import",
            kind="market_data",
            available=False,
            detail="Импорт CSV не реализован в этой сборке",
            endpoints=["POST /api/datasets"],
            notes=["Запрос вернёт 501: молчаливое создание пустого набора было бы хуже"],
        ),
        ProviderDto(
            provider_id="bcs",
            name="BCS broker",
            kind="broker",
            available=False,
            detail="Брокерский контур доступен только для paper-режима",
            endpoints=["/api/v1/bcs/connections", "/api/v1/bcs/capabilities"],
            notes=["Живая торговля не реализована: ордера не отправляются"],
        ),
    ]
    return ProviderListDto(items=items, total=len(items))


@router.post(
    "/api/datasets",
    status_code=501,
    summary="Импорт CSV (не реализован)",
    responses={501: {"description": "Импорт CSV отсутствует в этой сборке"}},
)
def create_dataset(payload: CsvImportRequest) -> JSONResponse:
    """Refuse CSV import explicitly instead of creating an empty manifest."""
    _ = payload
    raise NotImplementedFeatureError(
        "Импорт CSV пока не реализован: история загружается из MOEX ISS",
        code="csv_import_not_implemented",
        details={
            "requested": "POST /api/datasets",
            "alternative": "POST /api/v1/data/sync",
            "why": (
                "Создать манифест без разбора файла значило бы получить набор, "
                "указывающий на несуществующие данные"
            ),
        },
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _instrument_ids(manifest: dict[str, Any]) -> list[str]:
    raw = manifest.get("instruments")
    if isinstance(raw, str):
        try:
            entries = json.loads(raw or "[]")
        except json.JSONDecodeError:
            entries = []
    else:
        entries = raw or []
    identifiers: list[str] = []
    for entry in entries:
        if isinstance(entry, dict):
            value = entry.get("instrument_id") or entry.get("id") or entry.get("secid")
            if value:
                identifiers.append(str(value))
        elif entry:
            identifiers.append(str(entry))
    if not identifiers:
        symbol = str(manifest.get("symbol") or "").strip()
        if symbol:
            identifiers = [symbol]
    return list(dict.fromkeys(identifiers))


def _json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _offset(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        value = int(cursor)
    except ValueError as exc:
        raise ValidationError(
            "некорректный курсор",
            code="invalid_cursor",
            field_errors=[FieldError(field="cursor", message="некорректный курсор")],
        ) from exc
    if value < 0:
        raise ValidationError(
            "некорректный курсор",
            code="invalid_cursor",
            field_errors=[FieldError(field="cursor", message="некорректный курсор")],
        )
    return value


__all__ = [
    "CheckpointListDto",
    "CsvImportRequest",
    "ManifestDto",
    "ManifestListDto",
    "ProviderListDto",
    "QualityDto",
    "router",
]

_ = manifest_facts
