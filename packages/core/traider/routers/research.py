"""Research router: preflight for the training wizard.

``POST /api/v1/research/preflight`` resolves a training request *before* any
heavy work: blocking errors, warnings the user may accept, the cache estimate
and the fully resolved configuration. ``config_hash`` binds the client's "Run"
button to one configuration, so a stale UI cannot start a different run.

The ``train_experiment`` job handler is registered from here
(:func:`traider.research.trainer.register`) because this router owns the research
surface; ``routers/jobs.py`` owns the generic job endpoints.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ..dto import ApiModel, StrictRequest
from ..research import trainer as trainer_module
from ..research.preflight import DatasetFacts, run_preflight
from ..research.registry import ALGORITHM_CATALOG, available_algorithms

router = APIRouter(prefix="/api/v1/research", tags=["research"])

#: Default risk profile limits mirrored by ``preflight`` when none is given.
RISK_PROFILES: dict[str, dict[str, float]] = {
    "conservative": {
        "max_position_weight": 0.10,
        "max_gross_exposure": 0.50,
        "max_positions": 10,
        "stop_loss_pct": 0.05,
    },
    "default": {
        "max_position_weight": 0.20,
        "max_gross_exposure": 0.85,
        "max_positions": 10,
        "stop_loss_pct": 0.0,
    },
    "aggressive": {
        "max_position_weight": 0.35,
        "max_gross_exposure": 1.00,
        "max_positions": 20,
        "stop_loss_pct": 0.0,
    },
}


class PreflightRequest(StrictRequest):
    """Everything the wizard sends before starting a run."""

    dataset: str
    algorithms: list[str]
    preset: str = "technical"
    feature_ids: list[str] | None = None
    feature_selection: str = "auto"
    n_folds: int = 4
    horizon_bars: int = 3
    embargo_bars: int = 1
    test_fraction: float = 0.2
    risk_profile: str = "default"
    capital: str = "1000000"
    commission_bps: float = 5.0
    slippage_bps: float = 2.0
    graph: dict[str, Any] | None = None
    interval_min: int | None = None
    params: dict[str, Any] | None = None


class PreflightResponse(ApiModel):
    ready: bool
    errors: list[dict[str, Any]]
    warnings: list[dict[str, Any]]
    cache_estimate: dict[str, Any]
    effective_config: dict[str, Any]
    config_hash: str
    dependencies: dict[str, bool]
    graph_validation: dict[str, Any]
    checks: list[dict[str, Any]]
    dataset: dict[str, Any]


class AlgorithmLinkDto(ApiModel):
    algorithm_id: str
    href: str
    status: str


class ResearchIndexDto(ApiModel):
    preflight: str
    train_job_kind: str
    algorithms: list[AlgorithmLinkDto]
    risk_profiles: list[str]
    note: str


@router.get("", response_model=ResearchIndexDto, summary="Возможности исследовательского контура")
def research_index() -> ResearchIndexDto:
    """Advertise the research endpoints and which algorithms are runnable."""
    available = {entry.algorithm_id for entry in available_algorithms()}
    return ResearchIndexDto(
        preflight="/api/v1/research/preflight",
        train_job_kind="train_experiment",
        algorithms=[
            AlgorithmLinkDto(
                algorithm_id=entry.algorithm_id,
                href="/api/v1/catalog/algorithm-schemas",
                status="available" if entry.algorithm_id in available else entry.status,
            )
            for entry in ALGORITHM_CATALOG
        ],
        risk_profiles=sorted(RISK_PROFILES),
        note=(
            "Обучение запускается через POST /api/v1/jobs с kind=train_experiment; "
            "preflight обязателен, чтобы UI не отправлял заведомо невалидный конфиг"
        ),
    )


@router.post(
    "/preflight",
    response_model=PreflightResponse,
    summary="Проверить конфигурацию обучения до запуска",
    responses={
        200: {"description": "Конфигурация проверена (см. ready/errors)"},
        404: {"description": "Набор данных не найден"},
        422: {"description": "Некорректные поля запроса"},
    },
)
def preflight(payload: PreflightRequest) -> JSONResponse:
    """Resolve and validate a training request without touching heavy work."""
    facts = _dataset_facts(payload.dataset, payload.interval_min)
    profile = RISK_PROFILES.get(payload.risk_profile, RISK_PROFILES["default"])
    result = run_preflight(
        dataset=facts,
        algorithm_ids=payload.algorithms,
        feature_selection=payload.feature_selection,
        preset=payload.preset,
        n_folds=payload.n_folds,
        horizon_bars=payload.horizon_bars,
        embargo_bars=payload.embargo_bars,
        risk_profile=payload.risk_profile,
        profile=profile,
        capital=payload.capital,
        commission_bps=payload.commission_bps,
        slippage_bps=payload.slippage_bps,
        test_fraction=payload.test_fraction,
        feature_ids=payload.feature_ids,
        graph_payload=payload.graph,
        known_risk_profiles=tuple(RISK_PROFILES),
        params=payload.params,
    )
    body = result.to_dict()
    body["dataset"] = facts.to_dict()
    # Preflight is advisory: a not-ready config is still 200 so the wizard can
    # render every blocking error at once instead of one 422 per attempt.
    return JSONResponse(status_code=200, content=body)


def _dataset_facts(manifest_id: str, interval_min: int | None) -> DatasetFacts:
    """Measure the dataset; fall back to zeros when it does not exist yet."""
    try:
        measured = trainer_module.manifest_facts(manifest_id)
    except Exception:  # noqa: BLE001 - preflight reports, the client shows the error
        return DatasetFacts(manifest_id=manifest_id, interval_min=int(interval_min or 5))
    return DatasetFacts(
        manifest_id=str(measured.get("manifest_id") or manifest_id),
        dataset_hash=str(measured.get("dataset_hash") or ""),
        instrument_count=int(measured.get("instrument_count") or 0),
        bar_count=int(measured.get("bar_count") or 0),
        min_bars_per_instrument=int(measured.get("min_bars_per_instrument") or 0),
        coverage_ratio=float(measured.get("coverage_ratio") or 0.0),
        first_ts=measured.get("first_ts"),
        last_ts=measured.get("last_ts"),
        interval_min=int(interval_min or measured.get("interval_min") or 5),
        quality_ok=bool(measured.get("quality_ok", True)),
    )


def register_jobs() -> None:
    """Register the training handler (called from ``api`` startup)."""
    trainer_module.register()


__all__ = [
    "RISK_PROFILES",
    "PreflightRequest",
    "PreflightResponse",
    "register_jobs",
    "router",
]
