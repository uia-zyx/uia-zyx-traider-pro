"""Feature pipeline router.

Paths::

    POST /api/feature-graphs/validate                    -> structural validation only
    POST /api/datasets/{manifest_id}/feature-graphs/run   -> materialise a graph
    POST /api/datasets/{manifest_id}/features             -> materialise ad-hoc features
    POST /api/v1/feature-pipelines                       -> save a pipeline version
    GET  /api/v1/feature-pipelines                       -> page of pipelines
    GET  /api/v1/feature-pipelines/{pipeline_id}          -> one pipeline + latest version
    POST /api/v1/feature-pipelines/{pipeline_id}/versions-> append a version

Every compute endpoint returns the **actual** output shape plus the graph hash so
a client can prove which definition produced the numbers. Validation failures are
422 with per-node ``field_errors``; nothing is silently dropped.
"""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import polars as pl
from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from ..db import get_databases
from ..dto import ApiModel, StrictRequest
from ..errors import FieldError, NotFoundError, ValidationError
from ..ids import new_id
from ..research import features as F
from ..research import graph as G
from ..research import warmup as W
from ..research.trainer import load_dataset_frame
from ..timeutil import utc_now_iso

router = APIRouter(tags=["feature-pipelines"])

#: Hard limits that keep a request from materialising an unbounded matrix.
MAX_PREVIEW_ROWS = 500
MAX_FEATURES = 64


class GraphValidateRequest(StrictRequest):
    graph: dict[str, Any]


class GraphRunRequest(StrictRequest):
    graph: dict[str, Any] | None = None
    preset: str = "technical"
    horizon_bars: int = 3
    preview_rows: int = 50
    include_labels: bool = False


class FeatureComputeRequest(StrictRequest):
    preset: str | None = None
    feature_ids: list[str] | None = None
    preview_rows: int = 50
    include_state: bool = False


class NodeIssueDto(ApiModel):
    code: str
    message: str
    node_id: str
    severity: str


class GraphValidationDto(ApiModel):
    ok: bool
    label_isolated: bool
    graph_hash: str
    warmup: int
    order: list[str]
    feature_ids: list[str]
    errors: list[NodeIssueDto]
    warnings: list[NodeIssueDto]


class GraphRunDto(ApiModel):
    manifest_id: str
    dataset_hash: str
    graph_hash: str
    preset: str
    rows: int
    instruments: int
    feature_ids: list[str]
    warmup: int
    columns: list[str]
    preview: list[dict[str, Any]]
    validation: GraphValidationDto
    labels: dict[str, Any] | None = None
    cache: dict[str, Any]


class FeatureComputeDto(ApiModel):
    manifest_id: str
    dataset_hash: str
    impl_version: str
    preset: str | None = None
    feature_ids: list[str]
    rows: int
    instruments: int
    warmup: int
    columns: list[str]
    preview: list[dict[str, Any]]
    dropped_for_nan: int


class PipelineCreateRequest(StrictRequest):
    name: str
    graph: dict[str, Any]
    preset: str = "technical"


class PipelineVersionRequest(StrictRequest):
    graph: dict[str, Any]
    note: str = ""


class PipelineDto(ApiModel):
    pipeline_id: str
    name: str
    version: int
    preset: str
    graph_hash: str
    graph: dict[str, Any]
    validation: GraphValidationDto
    created_at: str
    updated_at: str


class PipelineListDto(ApiModel):
    items: list[PipelineDto]
    next_cursor: str | None = None
    total: int


# ---------------------------------------------------------------------------
# Graph validation / execution
# ---------------------------------------------------------------------------


@router.post(
    "/api/feature-graphs/validate",
    response_model=GraphValidationDto,
    summary="Проверить граф признаков без вычислений",
    responses={422: {"description": "Граф некорректен (список ошибок в теле)"}},
)
def validate_graph(payload: GraphValidateRequest) -> GraphValidationDto:
    """Validate a graph and return every issue with its node id."""
    graph = _load_graph(payload.graph)
    return _validation_dto(G.validate_graph(graph))


@router.post(
    "/api/datasets/{manifest_id}/feature-graphs/run",
    response_model=GraphRunDto,
    summary="Материализовать граф признаков на наборе данных",
    responses={
        404: {"description": "Набор данных не найден"},
        422: {"description": "Граф некорректен или данных недостаточно"},
    },
)
def run_feature_graph(manifest_id: str, payload: GraphRunRequest) -> GraphRunDto:
    """Compute a graph over the manifest and return a preview plus cache stats."""
    graph = (
        _load_graph(payload.graph)
        if payload.graph
        else G.preset_graph(payload.preset if payload.preset in F.PRESETS else "technical")
    )
    validation = _validation_dto(G.validate_graph(graph))
    if not validation.ok:
        raise ValidationError(
            "граф признаков содержит ошибки: вычисление отменено",
            code="invalid_feature_graph",
            field_errors=[
                FieldError(field=f"graph.{issue.node_id}", message=issue.message, code=issue.code)
                for issue in validation.errors
            ],
            details={"graph_hash": validation.graph_hash},
        )
    frame, dataset_hash, _manifest = load_dataset_frame(manifest_id)
    observations = G.compute_graph(
        frame,
        graph,
        dataset_hash=dataset_hash,
        horizon=int(payload.horizon_bars),
        use_cache=True,
    )
    if observations.height == 0:
        raise ValidationError(
            "после warmup не осталось наблюдений: истории слишком мало",
            code="empty_observations",
            details={"warmup": validation.warmup, "rows": frame.height},
        )
    labels_payload: dict[str, Any] | None = None
    if payload.include_labels:
        label_frame = G.compute_graph_labels(frame, graph, dataset_hash=dataset_hash)
        labels_payload = {
            "rows": label_frame.height,
            "columns": label_frame.columns,
            "available_at_rule": "label_available_at <= decision_at запрещено: метка только для обучения",
            "preview": _preview(label_frame, payload.preview_rows),
        }
    return GraphRunDto(
        manifest_id=manifest_id,
        dataset_hash=dataset_hash,
        graph_hash=validation.graph_hash,
        preset=str(graph.preset or payload.preset),
        rows=observations.height,
        instruments=int(observations["instrument_id"].n_unique()),
        feature_ids=list(validation.feature_ids),
        warmup=validation.warmup,
        columns=observations.columns,
        preview=_preview(observations, payload.preview_rows),
        validation=validation,
        labels=labels_payload,
        cache=_cache_session(),
    )


@router.post(
    "/api/datasets/{manifest_id}/features",
    response_model=FeatureComputeDto,
    summary="Материализовать набор признаков на наборе данных",
    responses={
        404: {"description": "Набор данных не найден"},
        422: {"description": "Неизвестные признаки или пустой результат"},
    },
)
def compute_features(manifest_id: str, payload: FeatureComputeRequest) -> FeatureComputeDto:
    """Compute ad-hoc features (preset or explicit ids) with warmup trimming."""
    selected = _resolve_feature_ids(payload.preset, payload.feature_ids)
    frame, dataset_hash, _manifest = load_dataset_frame(manifest_id)
    observations = F.compute_features(frame, selected, trim=True)
    if observations.height == 0:
        raise ValidationError(
            "после warmup не осталось наблюдений: увеличьте историю",
            code="empty_observations",
            details={"warmup": F.warmup_of(selected), "rows": frame.height},
        )
    present = [fid for fid in selected if fid in observations.columns]
    matrix = observations.select([pl.col(fid).cast(pl.Float64) for fid in present]).to_numpy()
    dropped = int(np.count_nonzero(~np.isfinite(matrix))) if matrix.size else 0
    return FeatureComputeDto(
        manifest_id=manifest_id,
        dataset_hash=dataset_hash,
        impl_version=F.FEATURES_IMPL_VERSION,
        preset=payload.preset,
        feature_ids=present,
        rows=observations.height,
        instruments=int(observations["instrument_id"].n_unique()),
        warmup=F.warmup_of(selected),
        columns=observations.columns,
        preview=_preview(observations, payload.preview_rows),
        dropped_for_nan=dropped,
    )


# ---------------------------------------------------------------------------
# Pipelines
# ---------------------------------------------------------------------------


@router.post(
    "/api/v1/feature-pipelines",
    status_code=201,
    response_model=PipelineDto,
    summary="Сохранить конвейер признаков",
    responses={422: {"description": "Граф некорректен"}},
)
def create_pipeline(payload: PipelineCreateRequest) -> JSONResponse:
    """Persist a new pipeline together with its first version."""
    graph = _load_graph(payload.graph)
    validation = _validation_dto(G.validate_graph(graph))
    if not validation.ok:
        raise ValidationError(
            "нельзя сохранить некорректный граф",
            code="invalid_feature_graph",
            field_errors=[
                FieldError(field=f"graph.{issue.node_id}", message=issue.message, code=issue.code)
                for issue in validation.errors
            ],
        )
    pipeline_id = new_id("pipe")
    now = utc_now_iso()
    db = get_databases().models
    with db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO feature_pipelines(pipeline_id, name, version, preset, graph, graph_hash,
                                          validation, created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                pipeline_id,
                payload.name,
                1,
                payload.preset,
                json.dumps(graph.to_dict(), ensure_ascii=False),
                validation.graph_hash,
                json.dumps(validation.model_dump(mode="json"), ensure_ascii=False),
                now,
                now,
            ),
        )
        tx.execute(
            """
            INSERT INTO feature_pipeline_versions(pipeline_id, version, graph, graph_hash, created_at)
            VALUES(?,?,?,?,?)
            """,
            (
                pipeline_id,
                1,
                json.dumps(graph.to_dict(), ensure_ascii=False),
                validation.graph_hash,
                now,
            ),
        )
    dto = PipelineDto(
        pipeline_id=pipeline_id,
        name=payload.name,
        version=1,
        preset=payload.preset,
        graph_hash=validation.graph_hash,
        graph=graph.to_dict(),
        validation=validation,
        created_at=now,
        updated_at=now,
    )
    return JSONResponse(status_code=201, content=dto.model_dump(mode="json"))


@router.get(
    "/api/v1/feature-pipelines",
    response_model=PipelineListDto,
    summary="Сохранённые конвейеры признаков",
)
def list_pipelines(
    limit: int = Query(default=50, ge=1, le=200, description="Размер страницы"),
    cursor: str | None = Query(default=None, description="Курсор следующей страницы"),
) -> PipelineListDto:
    """Page through saved pipelines with a stable ORDER BY."""
    offset = _offset(cursor)
    db = get_databases().models
    total = int(db.scalar("SELECT COUNT(*) FROM feature_pipelines") or 0)
    rows = db.query_all(
        "SELECT * FROM feature_pipelines ORDER BY created_at DESC, pipeline_id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )
    items = [_pipeline_dto(row) for row in rows]
    next_cursor = str(offset + limit) if offset + limit < total else None
    return PipelineListDto(items=items, next_cursor=next_cursor, total=total)


@router.get(
    "/api/v1/feature-pipelines/{pipeline_id}",
    response_model=PipelineDto,
    summary="Конвейер признаков",
    responses={404: {"description": "Конвейер не найден"}},
)
def get_pipeline(pipeline_id: str) -> PipelineDto:
    row = get_databases().models.query_one(
        "SELECT * FROM feature_pipelines WHERE pipeline_id=?", (pipeline_id,)
    )
    if row is None:
        raise NotFoundError(
            f"конвейер {pipeline_id} не найден",
            code="pipeline_not_found",
            details={"pipeline_id": pipeline_id},
        )
    return _pipeline_dto(row)


@router.post(
    "/api/v1/feature-pipelines/{pipeline_id}/versions",
    status_code=201,
    response_model=PipelineDto,
    summary="Добавить версию конвейера",
    responses={
        404: {"description": "Конвейер не найден"},
        422: {"description": "Граф некорректен"},
    },
)
def add_pipeline_version(pipeline_id: str, payload: PipelineVersionRequest) -> JSONResponse:
    """Append an immutable version; the pipeline row tracks the latest one."""
    graph = _load_graph(payload.graph)
    validation = _validation_dto(G.validate_graph(graph))
    if not validation.ok:
        raise ValidationError(
            "нельзя сохранить некорректный граф",
            code="invalid_feature_graph",
            field_errors=[
                FieldError(field=f"graph.{issue.node_id}", message=issue.message, code=issue.code)
                for issue in validation.errors
            ],
        )
    db = get_databases().models
    row = db.query_one(
        "SELECT * FROM feature_pipelines WHERE pipeline_id=?", (pipeline_id,)
    )
    if row is None:
        raise NotFoundError(
            f"конвейер {pipeline_id} не найден",
            code="pipeline_not_found",
            details={"pipeline_id": pipeline_id},
        )
    version = int(row["version"] or 1) + 1
    now = utc_now_iso()
    serialized = json.dumps(graph.to_dict(), ensure_ascii=False)
    with db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO feature_pipeline_versions(pipeline_id, version, graph, graph_hash, created_at)
            VALUES(?,?,?,?,?)
            """,
            (pipeline_id, version, serialized, validation.graph_hash, now),
        )
        tx.execute(
            """
            UPDATE feature_pipelines SET version=?, graph=?, graph_hash=?, validation=?, updated_at=?
             WHERE pipeline_id=?
            """,
            (
                version,
                serialized,
                validation.graph_hash,
                json.dumps(validation.model_dump(mode="json"), ensure_ascii=False),
                now,
                pipeline_id,
            ),
        )
    dto = PipelineDto(
        pipeline_id=pipeline_id,
        name=str(row["name"]),
        version=version,
        preset=str(row["preset"] or "technical"),
        graph_hash=validation.graph_hash,
        graph=graph.to_dict(),
        validation=validation,
        created_at=str(row["created_at"]),
        updated_at=now,
    )
    return JSONResponse(status_code=201, content=dto.model_dump(mode="json"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_graph(payload: dict[str, Any]) -> G.FeatureGraph:
    return G.FeatureGraph.from_dict(payload)


def _validation_dto(validation: G.ValidationResult) -> GraphValidationDto:
    return GraphValidationDto(
        ok=bool(validation.ok),
        label_isolated=bool(validation.label_isolated),
        graph_hash=validation.graph_hash,
        warmup=int(validation.warmup),
        order=list(validation.order),
        feature_ids=list(validation.feature_ids),
        errors=[
            NodeIssueDto(
                code=issue.code,
                message=issue.message,
                node_id=issue.node_id,
                severity="error",
            )
            for issue in validation.errors
        ],
        warnings=[
            NodeIssueDto(
                code=issue.code,
                message=issue.message,
                node_id=issue.node_id,
                severity="warning",
            )
            for issue in validation.warnings
        ],
    )


def _resolve_feature_ids(preset: str | None, feature_ids: list[str] | None) -> list[str]:
    """Explicit ids win; otherwise expand the preset (default: technical)."""
    selected = W.resolve_feature_ids(preset=preset, feature_ids=feature_ids)
    if len(selected) > MAX_FEATURES:
        raise ValidationError(
            f"слишком много признаков: {len(selected)} > {MAX_FEATURES}",
            code="too_many_features",
            field_errors=[FieldError(field="feature_ids", message=f"не более {MAX_FEATURES}")],
        )
    if not selected:
        raise ValidationError(
            "не выбрано ни одного признака",
            code="no_features",
            field_errors=[FieldError(field="feature_ids", message="required", code="required")],
        )
    return selected


def _preview(frame: pl.DataFrame, rows: int) -> list[dict[str, Any]]:
    """JSON-safe head of a frame (datetimes as ISO strings, NaN as null)."""
    limit = max(1, min(int(rows), MAX_PREVIEW_ROWS))
    head = frame.head(limit)
    payload: list[dict[str, Any]] = []
    for row in head.to_dicts():
        clean: dict[str, Any] = {}
        for key, value in row.items():
            if isinstance(value, float) and value != value:  # NaN
                clean[key] = None
            elif hasattr(value, "isoformat"):
                clean[key] = value.isoformat()
            else:
                clean[key] = value
        payload.append(clean)
    return payload


def _cache_session() -> dict[str, Any]:
    return W.cache_summary()


def _pipeline_dto(row: Any) -> PipelineDto:
    data = dict(row)
    graph_payload = _json_field(data.get("graph"), {})
    validation_payload = _json_field(data.get("validation"), {})
    graph = G.FeatureGraph.from_dict(graph_payload) if graph_payload else G.preset_graph("basic")
    validation = G.validate_graph(graph)
    stored = GraphValidationDto(
        ok=bool(validation_payload.get("ok", validation.ok)),
        label_isolated=bool(validation_payload.get("label_isolated", validation.label_isolated)),
        graph_hash=str(validation_payload.get("graph_hash") or validation.graph_hash),
        warmup=int(validation_payload.get("warmup", validation.warmup)),
        order=list(validation_payload.get("order") or validation.order),
        feature_ids=list(validation_payload.get("feature_ids") or validation.feature_ids),
        errors=[NodeIssueDto(**item) for item in validation_payload.get("errors", [])],
        warnings=[NodeIssueDto(**item) for item in validation_payload.get("warnings", [])],
    )
    return PipelineDto(
        pipeline_id=str(data["pipeline_id"]),
        name=str(data["name"]),
        version=int(data.get("version") or 1),
        preset=str(data.get("preset") or "technical"),
        graph_hash=str(data.get("graph_hash") or stored.graph_hash),
        graph=graph.to_dict(),
        validation=stored,
        created_at=str(data["created_at"]),
        updated_at=str(data["updated_at"]),
    )


def _json_field(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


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
    "MAX_FEATURES",
    "MAX_PREVIEW_ROWS",
    "FeatureComputeDto",
    "FeatureComputeRequest",
    "GraphRunDto",
    "GraphRunRequest",
    "GraphValidateRequest",
    "GraphValidationDto",
    "PipelineDto",
    "router",
]
