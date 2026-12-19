"""Catalog and pipeline-introspection router.

Owns the read-mostly surface the training wizard needs::

    GET  /api/v1/catalog/features            -> feature catalog with units/warmup
    GET  /api/v1/catalog/algorithm-schemas   -> algorithm schemas + availability
    GET  /api/v1/catalog/cache-artifacts     -> registered cache artifacts (paged)
    GET  /api/cache/artifacts/{artifact_id}  -> one artifact row
    POST /api/cache/warmup                   -> build the feature cache headlessly
    POST /api/cache/verify                   -> verify (POST alias; GET lives in cache.py)
    POST /api/cache/gc/preview               -> preview (POST alias)
    GET  /api/runs/{run_id}/causality-report -> stored causality checks
    GET  /api/v1/experiments/{job_id}/trials -> trials of a training job

The GET variants of ``cache/stats``, ``cache/verify`` and ``cache/gc/preview``
already live in :mod:`traider.routers.cache`; this module deliberately does not
redeclare them so one route has exactly one owner.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from ..cache import LEVELS, get_artifact_cache
from ..db import get_databases
from ..dto import ApiModel, StrictRequest
from ..errors import FieldError, NotFoundError, ValidationError
from ..research import features as F
from ..research import warmup as W
from ..research.registry import ALGORITHM_CATALOG, catalog_status, catalog_reason

router = APIRouter(tags=["pipeline"])


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


class FeatureDto(ApiModel):
    feature_id: str
    description: str
    units: str
    warmup: int
    preset: str
    source: str
    inputs: list[str]
    causal: bool
    params: dict[str, Any]


class FeatureGraphPresetDto(ApiModel):
    preset_id: str
    label: str
    description: str = ""
    feature_ids: list[str] = []
    graph: dict[str, Any] = {}


class FeatureCatalogDto(ApiModel):
    impl_version: str
    presets: list[str]
    total: int
    items: list[FeatureDto]
    note: str
    graph_presets: list[FeatureGraphPresetDto] = []


class AlgorithmParamDto(ApiModel):
    name: str
    label: str
    kind: str
    default: Any
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    options: list[str] = []
    help: str = ""


class AlgorithmSchemaDto(ApiModel):
    algorithm_id: str
    label: str
    family: str
    task: str
    status: str
    reason: str
    requires: list[str]
    dependencies_available: bool
    missing: list[str]
    default_params: dict[str, Any]
    supported_horizons: list[int]
    prediction_horizons: list[int]
    observation_intervals: list[int]
    param_schema: list[AlgorithmParamDto]
    input_schema: str = ""
    output_schema: str = ""
    limitations: list[str] = []
    supports_resume: bool = False
    artifact_format: str = ""


class AlgorithmCatalogDto(ApiModel):
    total: int
    items: list[AlgorithmSchemaDto]
    tasks: list[dict[str, str]] = []


class CacheArtifactDto(ApiModel):
    artifact_id: str
    kind: str
    cache_key: str
    size_bytes: int
    dtype: str | None = None
    shape: str | None = None
    pins: int = 0
    hits: int = 0
    created_at: str
    verified_at: str | None = None
    checksum: str = ""


class CacheArtifactListDto(ApiModel):
    items: list[CacheArtifactDto]
    next_cursor: str | None = None
    total: int
    levels: list[str]


class WarmupRequest(StrictRequest):
    dataset: str
    preset: str = "technical"
    feature_ids: list[str] | None = None
    graph: dict[str, Any] | None = None
    horizon_bars: int = 3


class WarmupResponse(ApiModel):
    dataset: str
    dataset_hash: str
    preset: str
    feature_ids: list[str]
    rows: int
    instruments: int
    warmup: int
    artifacts: list[dict[str, Any]]
    cache: dict[str, Any]


class CausalityCheckDto(ApiModel):
    name: str
    passed: bool
    detail: dict[str, Any]


class CausalityReportDto(ApiModel):
    run_id: str
    experiment_id: str | None = None
    job_id: str | None = None
    pass_count: int
    fail_count: int
    ok: bool
    checks: list[dict[str, Any]]
    created_at: str


class TrialDto(ApiModel):
    trial_number: int
    status: str
    params: dict[str, Any]
    metrics: dict[str, Any]
    created_at: str


class TrialListDto(ApiModel):
    job_id: str
    experiment_id: str | None = None
    total: int
    items: list[TrialDto]


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


@router.get(
    "/api/v1/catalog/features",
    response_model=FeatureCatalogDto,
    summary="Каталог признаков",
)
def feature_catalog(
    preset: str | None = Query(default=None, description="Фильтр по пресету"),
) -> FeatureCatalogDto:
    """Every registered feature with its units and warmup requirement."""
    if preset is not None and preset not in F.PRESETS:
        raise ValidationError(
            f"неизвестный пресет {preset!r}",
            code="unknown_feature_preset",
            field_errors=[
                FieldError(field="preset", message=f"допустимо: {list(F.PRESETS)}", code="unknown")
            ],
        )
    entries = F.catalog_entries(preset)
    items = [
        FeatureDto(
            feature_id=str(entry["feature_id"]),
            description=str(entry["description"]),
            units=str(entry["units"]),
            warmup=int(entry["warmup"]),
            preset=str(entry.get("preset") or ""),
            source=str(entry.get("source") or ""),
            inputs=list(entry.get("inputs") or []),
            causal=bool(entry.get("causal", True)),
            params=dict(entry.get("params") or {}),
        )
        for entry in entries
    ]
    return FeatureCatalogDto(
        impl_version=F.FEATURES_IMPL_VERSION,
        presets=list(F.PRESETS),
        total=len(items),
        items=items,
        graph_presets=_graph_presets(),
        note=(
            "warmup — сколько баров нужно до первого валидного значения; "
            "причинность обеспечивается только обратными окнами"
        ),
    )


FEATURE_PRESET_LABELS: dict[str, tuple[str, str]] = {
    "scalping": ("Скальпинг", "Короткий импульс, форма свечи и относительный объём"),
    "speculative": ("Спекулятивные акции", "Импульс, пробой, диапазон и относительная сила"),
    "intraday": ("Внутридневная торговля", "Тренд, волатильность и состояние рынка"),
    "breakout": ("Пробои", "Исторические экстремумы и подтверждение объёмом"),
    "adaptive": ("Адаптивный", "Компактные признаки цены, объёма и структуры рынка"),
    "basic": ("Базовый", "Доходность, волатильность, относительный объём и маски"),
    "technical": ("Технический", "EMA, RSI, ATR, MACD и Bollinger z-score"),
    "portfolio": ("Портфельный", "Кросс-секционные ранги, широта рынка и состояние портфеля"),
    "momentum": ("Моментум", "Импульс цены, тренд и относительный объём"),
    "mean_reversion": ("Возврат к среднему", "RSI, Bollinger, волатильность и ATR"),
    "volatility": ("Волатильность", "Дисперсия, ATR, диапазон и объём"),
    "volume": ("Объём", "Относительный объём и флаги торгуемости"),
}


def _graph_presets() -> list[FeatureGraphPresetDto]:
    """Ready-made graphs for every preset.

    The graph is the backend's canonical topology (source → resample →
    indicators → normalize → assemble → model input, plus an isolated label
    branch); the UI applies it as-is instead of assembling nodes by hand.
    """
    from ..research import graph as G

    presets: list[FeatureGraphPresetDto] = []
    for preset in F.PRESETS:
        label, description = FEATURE_PRESET_LABELS.get(preset, (preset, ""))
        graph = G.preset_graph(preset)
        presets.append(
            FeatureGraphPresetDto(
                preset_id=preset,
                label=label,
                description=description,
                feature_ids=list(F.preset_features(preset)),
                graph=graph.to_dict(),
            )
        )
    return presets


@router.get(
    "/api/v1/catalog/algorithm-schemas",
    response_model=AlgorithmCatalogDto,
    summary="Схемы алгоритмов обучения и их доступность",
)
def algorithm_schemas() -> AlgorithmCatalogDto:
    """Describe every algorithm, including its typed parameters and horizons."""
    from ..research.gbdt import dependency_report

    report = dependency_report()
    items: list[AlgorithmSchemaDto] = []
    for spec in ALGORITHM_CATALOG:
        missing = [module for module in spec.requires if not report.get(module, False)]
        items.append(
            AlgorithmSchemaDto(
                algorithm_id=spec.algorithm_id,
                label=spec.label,
                family=spec.family,
                task=spec.task,
                status=catalog_status(spec),
                reason=catalog_reason(spec),
                requires=list(spec.requires),
                dependencies_available=not missing,
                missing=missing,
                default_params=dict(spec.default_params),
                supported_horizons=[int(item) for item in spec.prediction_horizons],
                prediction_horizons=[int(item) for item in spec.prediction_horizons],
                observation_intervals=[int(item) for item in spec.observation_intervals],
                param_schema=[
                    AlgorithmParamDto(**item.to_dict()) for item in spec.param_schema
                ],
                input_schema=spec.input_schema,
                output_schema=spec.output_schema,
                limitations=list(spec.limitations),
                supports_resume=bool(spec.supports_resume),
                artifact_format=spec.artifact_format,
            )
        )
    return AlgorithmCatalogDto(
        total=len(items),
        items=items,
        tasks=[
            {"task": "ranking", "label": "Ранжирование инструментов"},
            {"task": "regression", "label": "Прогноз доходности"},
            {"task": "portfolio", "label": "Управление портфелем"},
        ],
    )


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def _artifact_dto(row: Any) -> CacheArtifactDto:
    data = dict(row)
    return CacheArtifactDto(
        artifact_id=str(data["artifact_id"]),
        kind=str(data["kind"]),
        cache_key=str(data.get("cache_key") or ""),
        size_bytes=int(data.get("size_bytes") or 0),
        dtype=data.get("dtype"),
        shape=data.get("shape"),
        pins=int(data.get("pins") or 0),
        hits=int(data.get("hits") or 0),
        created_at=str(data["created_at"]),
        verified_at=data.get("verified_at"),
        checksum=str(data.get("checksum") or ""),
    )


@router.get(
    "/api/v1/catalog/cache-artifacts",
    response_model=CacheArtifactListDto,
    summary="Зарегистрированные артефакты кэша",
)
def cache_artifacts(
    kind: str | None = Query(default=None, description="Фильтр по уровню кэша"),
    limit: int = Query(default=50, ge=1, le=200, description="Размер страницы"),
    cursor: str | None = Query(default=None, description="Курсор следующей страницы"),
) -> CacheArtifactListDto:
    """Page through ``cache_artifacts`` with a stable ORDER BY."""
    if kind is not None and kind not in LEVELS:
        raise ValidationError(
            f"неизвестный уровень кэша {kind!r}",
            code="unknown_cache_level",
            field_errors=[FieldError(field="kind", message=f"допустимо: {list(LEVELS)}")],
        )
    offset = _offset(cursor)
    db = get_databases().models
    where = "WHERE kind=?" if kind else ""
    params: tuple[Any, ...] = (kind,) if kind else ()
    total = int(db.scalar(f"SELECT COUNT(*) FROM cache_artifacts {where}", params) or 0)
    rows = db.query_all(
        f"SELECT * FROM cache_artifacts {where} ORDER BY created_at DESC, artifact_id DESC"
        " LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    items = [_artifact_dto(row) for row in rows]
    next_cursor = str(offset + limit) if offset + limit < total else None
    return CacheArtifactListDto(
        items=items, next_cursor=next_cursor, total=total, levels=list(LEVELS)
    )


@router.get(
    "/api/v1/cache/artifacts/{artifact_id}",
    response_model=CacheArtifactDto,
    summary="Один артефакт кэша",
    responses={404: {"description": "Артефакт не найден"}},
)
@router.get(
    "/api/cache/artifacts/{artifact_id}",
    response_model=CacheArtifactDto,
    include_in_schema=False,
)
def cache_artifact(artifact_id: str) -> CacheArtifactDto:
    row = get_databases().models.query_one(
        "SELECT * FROM cache_artifacts WHERE artifact_id=?", (artifact_id,)
    )
    if row is None:
        raise NotFoundError(
            f"артефакт кэша {artifact_id} не найден",
            code="cache_artifact_not_found",
            details={"artifact_id": artifact_id},
        )
    return _artifact_dto(row)


@router.post(
    "/api/v1/cache/warmup",
    response_model=WarmupResponse,
    summary="Прогреть кэш признаков для набора данных",
    responses={
        404: {"description": "Набор данных не найден"},
        422: {"description": "Некорректный граф или признаки"},
    },
)
@router.post(
    "/api/cache/warmup",
    response_model=WarmupResponse,
    include_in_schema=False,
)
def cache_warmup(payload: WarmupRequest) -> WarmupResponse:
    """Compute features once so a later training run is a pure cache hit.

    Honest by construction: the response reports rows actually produced and the
    artifacts the cache registered — it never claims a warm-up that did not run.
    """
    result = W.warm_dataset_cache(
        dataset=payload.dataset,
        preset=payload.preset,
        feature_ids=payload.feature_ids,
        graph_payload=payload.graph,
        horizon_bars=int(payload.horizon_bars),
    )
    return WarmupResponse(**result.to_dict())


@router.post(
    "/api/v1/cache/verify",
    summary="Проверить целостность кэша (POST-алиас)",
)
@router.post("/api/cache/verify", include_in_schema=False)
def cache_verify_post() -> JSONResponse:
    """Same verification as the GET form, for clients that only issue POSTs."""
    return JSONResponse(status_code=200, content=get_artifact_cache().verify())


@router.post(
    "/api/v1/cache/gc/preview",
    summary="Предпросмотр сборки мусора (POST-алиас)",
)
@router.post("/api/cache/gc/preview", include_in_schema=False)
def gc_preview_post(
    keep_last: int = Query(default=0, ge=0, le=100_000),
) -> JSONResponse:
    return JSONResponse(
        status_code=200, content=get_artifact_cache().gc_preview(keep_last=keep_last)
    )


# ---------------------------------------------------------------------------
# Causality + trials
# ---------------------------------------------------------------------------


@router.get(
    "/api/runs/{run_id}/causality-report",
    response_model=CausalityReportDto,
    summary="Отчёт о причинности запуска",
    responses={404: {"description": "Отчёт не найден"}},
)
@router.get(
    "/api/v1/runs/{run_id}/causality-report",
    response_model=CausalityReportDto,
    include_in_schema=False,
)
def causality_report(run_id: str) -> CausalityReportDto:
    """Stored purge/embargo checks for one run."""
    row = get_databases().models.query_one(
        "SELECT * FROM causality_reports WHERE run_id=?", (run_id,)
    )
    if row is None:
        raise NotFoundError(
            f"отчёт о причинности {run_id} не найден",
            code="causality_report_not_found",
            details={"run_id": run_id},
        )
    data = dict(row)
    checks = _json_list(data.get("checks"))
    return CausalityReportDto(
        run_id=str(data["run_id"]),
        experiment_id=data.get("experiment_id"),
        job_id=data.get("job_id"),
        pass_count=int(data.get("pass_count") or 0),
        fail_count=int(data.get("fail_count") or 0),
        ok=int(data.get("fail_count") or 0) == 0,
        checks=checks,
        created_at=str(data["created_at"]),
    )


@router.get(
    "/api/v1/experiments/{job_id}/trials",
    response_model=TrialListDto,
    summary="Испытания обучения по задаче",
    responses={404: {"description": "Задача не найдена"}},
)
def experiment_trials(job_id: str) -> TrialListDto:
    """Every trial recorded for the experiment produced by ``job_id``."""
    db = get_databases().models
    row = db.query_one(
        "SELECT experiment_id FROM experiments WHERE job_id=? ORDER BY created_at DESC LIMIT 1",
        (job_id,),
    )
    if row is None:
        raise NotFoundError(
            f"по задаче {job_id} экспериментов не найдено",
            code="experiment_not_found",
            details={"job_id": job_id},
        )
    experiment_id = str(row["experiment_id"])
    rows = db.query_all(
        "SELECT * FROM experiment_trials WHERE experiment_id=? ORDER BY trial_number",
        (experiment_id,),
    )
    items = [
        TrialDto(
            trial_number=int(item["trial_number"]),
            status=str(item["status"]),
            params=_json_dict(item.get("params")),
            metrics=_json_dict(item.get("metrics")),
            created_at=str(item["created_at"]),
        )
        for item in rows
    ]
    return TrialListDto(
        job_id=job_id, experiment_id=experiment_id, total=len(items), items=items
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


def _json_list(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []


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
    "AlgorithmCatalogDto",
    "CacheArtifactDto",
    "CausalityReportDto",
    "FeatureCatalogDto",
    "TrialListDto",
    "WarmupRequest",
    "WarmupResponse",
    "router",
]

_ = CausalityCheckDto
