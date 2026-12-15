"""Read-only renderers and horizon validation (spec §15/§11).

Two small surfaces that the spec lists but that had no implementation:

* **Renderers** — a fixed catalogue of server-defined chart renderers. The UI
  asks which renderers exist and what payload each accepts, then posts a query
  for a specific one. The only renderer with a real data source in this build is
  ``equity``, which reads the equity curve of a finished experiment out of
  ``experiments.equity`` (measured by the backtester, never synthesised).
  Unknown renderers are a structured 404, not an empty chart.

* **Horizon validation** — tells the Lab what a horizon in bars actually means
  given the bar interval, and what purge/embargo window it forces on the
  walk-forward split. It is pure arithmetic on the *request* plus, when a
  dataset is supplied, the measured dataset facts: no training runs, no guessed
  numbers.

Both endpoints are read-only (spec: GET must not start heavy work) and return
explicit ``unavailable`` reasons when their input does not exist yet.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from ..causality import PurgeRule
from ..db import get_databases
from ..dto import ApiModel, StrictRequest
from ..errors import FieldError, NotFoundError, ValidationError
from ..research.splits import make_folds
from ..screener.engine import SCREENER_HORIZONS

router = APIRouter(tags=["renderers"])

#: Renderers this build can actually produce.
RENDERERS: tuple[dict[str, Any], ...] = (
    {
        "renderer_id": "equity",
        "title": "Кривая капитала",
        "description": "Кривая equity эксперимента, измеренная бэктестером",
        "available": True,
        "kind": "series",
        "source": "experiments.equity",
        "fields": ["step", "equity", "drawdown"],
        "x": "step",
        "series": ["equity", "drawdown"],
    },
    {
        "renderer_id": "drawdown",
        "title": "Просадка",
        "description": "Просадка по кривой капитала",
        "available": True,
        "kind": "series",
        "source": "experiments.equity",
        "fields": ["step", "drawdown"],
        "x": "step",
        "series": ["drawdown"],
    },
    {
        "renderer_id": "candles",
        "title": "Свечи",
        "description": "Свечной график по барам датасета",
        "available": True,
        "kind": "series",
        "source": "bars",
        "fields": ["ts", "open", "high", "low", "close", "volume"],
        "x": "ts",
        "series": ["close"],
    },
    {
        "renderer_id": "positions",
        "title": "Позиции",
        "description": "Открытые позиции счёта",
        "available": True,
        "kind": "table",
        "source": "oms.positions",
        "fields": ["instrument_id", "quantity", "avg_price", "market_value", "unrealized_pnl"],
        "x": None,
        "series": [],
    },
)


class RendererDto(ApiModel):
    renderer_id: str
    title: str
    description: str
    available: bool
    kind: str
    source: str
    fields: list[str]
    x: str | None = None
    series: list[str] = []


class RendererListDto(ApiModel):
    total: int
    items: list[RendererDto]
    note: str = ""


class RendererSchemaDto(ApiModel):
    renderer_id: str
    title: str
    query: dict[str, Any]
    response: dict[str, Any]


class EquityQueryRequest(StrictRequest):
    experiment_id: str | None = None
    job_id: str | None = None
    run_id: str | None = None
    limit: int = 2000


class EquityQueryResponse(ApiModel):
    renderer_id: str = "equity"
    experiment_id: str
    available: bool
    reason: str = ""
    points: list[dict[str, Any]] = []
    returned: int = 0
    metrics: dict[str, Any] = {}


class HorizonValidateRequest(StrictRequest):
    interval_min: int = 5
    horizon_min: int | None = None
    horizon_bars: int | None = None
    embargo_bars: int = 1
    n_folds: int = 4
    test_fraction: float = 0.2
    dataset: str | None = None


class HorizonValidateResponse(ApiModel):
    ok: bool
    interval_min: int
    horizon_bars: int
    horizon_min: int
    purge_minutes: float
    embargo_minutes: float
    embargo_bars: int
    n_folds: int
    test_fraction: float
    supported_horizons: list[int]
    supported: bool
    dataset: str | None = None
    folds: list[dict[str, Any]] = []
    warnings: list[str] = []
    blockers: list[dict[str, str]] = []
    note: str = ""


def _fe(field: str, message: str, code: str = "invalid") -> FieldError:
    return FieldError(field=field, message=message, code=code)


@router.get("/api/renderers", response_model=RendererListDto, summary="Доступные рендереры")
def list_renderers() -> RendererListDto:
    items = [RendererDto(**spec) for spec in RENDERERS]
    return RendererListDto(
        total=len(items),
        items=items,
        note="Рендереры строят график по данным, измеренным сервером; пустая серия — честный пустой ответ",
    )


@router.get(
    "/api/renderers/{renderer_id}/schema",
    response_model=RendererSchemaDto,
    summary="Схема запроса рендерера",
    responses={404: {"description": "Рендерер не найден"}},
)
def renderer_schema(renderer_id: str) -> RendererSchemaDto:
    for spec in RENDERERS:
        if spec["renderer_id"] == renderer_id:
            return RendererSchemaDto(
                renderer_id=renderer_id,
                title=str(spec["title"]),
                query={
                    "type": "object",
                    "properties": {
                        "experiment_id": {"type": "string"},
                        "job_id": {"type": "string"},
                        "run_id": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 10000},
                    },
                    "additionalProperties": False,
                },
                response={
                    "type": "object",
                    "properties": {
                        "renderer_id": {"type": "string"},
                        "experiment_id": {"type": "string"},
                        "available": {"type": "boolean"},
                        "reason": {"type": "string"},
                        "points": {"type": "array", "items": {"type": "object"}},
                        "metrics": {"type": "object"},
                    },
                },
            )
    raise NotFoundError(
        f"рендерер {renderer_id!r} не найден",
        code="renderer_not_found",
        details={"renderer_id": renderer_id, "available": [spec["renderer_id"] for spec in RENDERERS]},
    )


@router.post(
    "/api/renderers/equity/query",
    response_model=EquityQueryResponse,
    summary="Кривая капитала эксперимента",
    responses={404: {"description": "Эксперимент не найден"}},
)
def equity_query(payload: EquityQueryRequest) -> EquityQueryResponse:
    """Return the measured equity curve of a finished experiment.

    The lookup accepts an ``experiment_id``, a training ``job_id`` or a
    causality ``run_id``; exactly one must be resolved. When the experiment is
    still running the response says so (``available: false`` with a reason)
    instead of returning a flat line.
    """
    db = get_databases().models
    row: Any = None
    if payload.experiment_id:
        row = db.query_one(
            "SELECT * FROM experiments WHERE experiment_id=?", (payload.experiment_id,)
        )
    elif payload.job_id:
        row = db.query_one(
            "SELECT * FROM experiments WHERE job_id=? ORDER BY created_at DESC LIMIT 1",
            (payload.job_id,),
        )
    elif payload.run_id:
        report = db.query_one(
            "SELECT experiment_id FROM causality_reports WHERE run_id=?", (payload.run_id,)
        )
        if report is not None and report.get("experiment_id"):
            row = db.query_one(
                "SELECT * FROM experiments WHERE experiment_id=?",
                (str(report["experiment_id"]),),
            )
    else:
        raise ValidationError(
            "укажите experiment_id, job_id или run_id",
            code="missing_experiment_reference",
            field_errors=[
                _fe("experiment_id", "нужен один из: experiment_id, job_id, run_id", "required")
            ],
        )

    if row is None:
        raise NotFoundError(
            "эксперимент не найден",
            code="experiment_not_found",
            details={
                "experiment_id": payload.experiment_id,
                "job_id": payload.job_id,
                "run_id": payload.run_id,
            },
        )

    data = dict(row)
    status = str(data.get("status") or "")
    experiment_id = str(data["experiment_id"])
    try:
        equity = json.loads(data.get("equity") or "[]")
    except json.JSONDecodeError:
        equity = []
    try:
        metrics = json.loads(data.get("metrics") or "{}")
    except json.JSONDecodeError:
        metrics = {}

    if status != "succeeded":
        return EquityQueryResponse(
            experiment_id=experiment_id,
            available=False,
            reason=f"эксперимент в статусе «{status}»: кривая капитала ещё не рассчитана",
            points=[],
            returned=0,
            metrics=metrics if isinstance(metrics, dict) else {},
        )
    if not equity:
        return EquityQueryResponse(
            experiment_id=experiment_id,
            available=False,
            reason="эксперимент завершён, но кривая капитала пуста (сделок не было)",
            points=[],
            returned=0,
            metrics=metrics if isinstance(metrics, dict) else {},
        )

    limit = max(1, min(int(payload.limit), 10_000))
    points = [item for item in equity if isinstance(item, dict)][:limit]
    return EquityQueryResponse(
        experiment_id=experiment_id,
        available=True,
        points=points,
        returned=len(points),
        metrics=metrics if isinstance(metrics, dict) else {},
    )


@router.post(
    "/api/horizons/validate",
    response_model=HorizonValidateResponse,
    summary="Проверить горизонт и параметры purge/embargo",
)
def validate_horizon(payload: HorizonValidateRequest) -> JSONResponse:
    """Validate a horizon against the product grid and compute the purge rule.

    The product grid is fixed (5/15/30/60/120/180/360 minutes). Purge is
    ``horizon * interval`` and embargo is ``embargo_bars * interval`` — the
    same arithmetic the trainer uses, so the Lab can show the user exactly what
    the walk-forward split will drop before a run is queued.
    """
    if payload.interval_min not in (1, 5, 10, 15, 30, 60, 120, 180, 360):
        raise ValidationError(
            f"интервал {payload.interval_min} мин не поддерживается",
            code="unsupported_interval",
            field_errors=[_fe("interval_min", "допустимо: 1,5,10,15,30,60,120,180,360")],
        )
    if payload.horizon_bars is None and payload.horizon_min is None:
        raise ValidationError(
            "укажите horizon_min или horizon_bars",
            code="missing_horizon",
            field_errors=[_fe("horizon_min", "нужен горизонт", "required")],
        )
    if payload.horizon_bars is not None:
        horizon_bars = int(payload.horizon_bars)
        horizon_min = horizon_bars * payload.interval_min
    else:
        horizon_min = int(payload.horizon_min or 0)
        if horizon_min % payload.interval_min != 0:
            raise ValidationError(
                f"горизонт {horizon_min} мин не кратен интервалу {payload.interval_min} мин",
                code="horizon_not_aligned",
                field_errors=[
                    _fe("horizon_min", f"должен быть кратен {payload.interval_min}", "not_aligned")
                ],
            )
        horizon_bars = horizon_min // payload.interval_min
    if horizon_bars < 1:
        raise ValidationError(
            "горизонт должен быть положительным",
            code="invalid_horizon",
            field_errors=[_fe("horizon_bars", "минимум 1 бар")],
        )

    purge = PurgeRule.from_minutes(
        max(1, horizon_bars * payload.interval_min),
        embargo_minutes=max(0, payload.embargo_bars * payload.interval_min),
    )
    supported = horizon_min in SCREENER_HORIZONS
    warnings: list[str] = []
    blockers: list[dict[str, str]] = []
    if not supported:
        warnings.append(
            f"горизонт {horizon_min} мин вне сетки продукта "
            f"{list(SCREENER_HORIZONS)}; скринер его не оценивает"
        )

    folds: list[dict[str, Any]] = []
    dataset_id = (payload.dataset or "").strip() or None
    if dataset_id:
        manifest = get_databases().models.query_one(
            "SELECT * FROM dataset_manifests WHERE manifest_id=?", (dataset_id,)
        )
        if manifest is None:
            raise NotFoundError(
                f"набор данных {dataset_id} не найден",
                code="dataset_not_found",
                details={"manifest_id": dataset_id},
            )
        from ..research.trainer import manifest_facts

        facts = manifest_facts(dataset_id)
        min_bars = int(facts.get("min_bars_per_instrument") or 0)
        if min_bars <= 0:
            blockers.append(
                {"code": "dataset_empty", "message": "В наборе нет баров для расчёта фолдов"}
            )
        else:
            try:
                fold_set = make_folds(
                    min_bars,
                    n_folds=max(1, int(payload.n_folds)),
                    purge=purge,
                    test_fraction=float(payload.test_fraction),
                )
                folds = [
                    {
                        "fold_index": fold.fold_index,
                        "n_train": fold.n_train,
                        "n_validation": fold.n_validation,
                        "train_start": str(getattr(fold, "train_start", "")),
                        "train_end": str(getattr(fold, "train_end", "")),
                        "validation_end": str(getattr(fold, "validation_end", "")),
                    }
                    for fold in fold_set.folds
                ]
                for fold_info in folds:
                    if int(fold_info["n_train"]) < 30:
                        warnings.append(
                            f"в фолде {fold_info['fold_index']} всего {fold_info['n_train']} "
                            "обучающих примеров"
                        )
            except ValidationError as exc:
                blockers.append({"code": exc.code, "message": exc.message})
    else:
        warnings.append(
            "набор данных не указан: расчёт фолдов пропущен, показаны только параметры purge"
        )

    response = HorizonValidateResponse(
        ok=not blockers,
        interval_min=payload.interval_min,
        horizon_bars=horizon_bars,
        horizon_min=horizon_min,
        purge_minutes=purge.horizon.total_seconds() / 60.0,
        embargo_minutes=purge.embargo.total_seconds() / 60.0,
        embargo_bars=int(payload.embargo_bars),
        n_folds=int(payload.n_folds),
        test_fraction=float(payload.test_fraction),
        supported_horizons=list(SCREENER_HORIZONS),
        supported=supported,
        dataset=dataset_id,
        folds=folds,
        warnings=warnings,
        blockers=blockers,
        note=(
            "purge = horizon_bars × interval_min; embargo = embargo_bars × interval_min. "
            "Эти же значения применяет тренер, поэтому split не пересекает границу метки."
        ),
    )
    return JSONResponse(status_code=200, content=response.model_dump(mode="json"))
