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

import json
from dataclasses import replace
from typing import Any, Literal

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from ..db import get_databases
from ..dto import ApiModel, StrictRequest
from ..errors import NotFoundError, ValidationError
from ..research import fees as FEES
from ..research import presets as RESEARCH_PRESETS
from ..research import protocol as P
from ..research import trainer as trainer_module
from ..research.preflight import DatasetFacts, run_preflight
from ..research.registry import ALGORITHM_CATALOG, available_algorithms, catalog_status, require_active_algorithm

router = APIRouter(prefix="/api/v1/research", tags=["research"])

class MarginScenarioDto(ApiModel):
    leverage: int
    net: float
    stress_net: float
    max_drawdown: float
    fills: int
    interest: float
    liquidations: int
    target_months: int
    diagnostic_net: float
    diagnostic_drawdown: float
    diagnostic_fills: int
    diagnostic_interest: float
    diagnostic_liquidations: int
    months: list[dict[str, Any]]


class MarginStudyDto(ApiModel):
    research_only: bool
    period: str
    symbols: list[str]
    annual_rate: float
    maintenance: float
    initial_capital: float
    result: MarginScenarioDto


@router.get("/margin-study", response_model=MarginStudyDto)
def margin_study(leverage: int = Query(default=1, ge=1, le=5)) -> MarginStudyDto:
    """Archived historical experiment only; cannot modify a trading account."""
    from pathlib import Path
    raw = json.loads((Path(__file__).parent.parent / "research" / "margin_results.json").read_text(encoding="utf-8"))
    return MarginStudyDto(
        **{k: raw[k] for k in ("research_only", "period", "symbols", "annual_rate", "maintenance", "initial_capital")},
        result=MarginScenarioDto(**next(r for r in raw["results"] if r["leverage"] == leverage)),
    )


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
    "concentrated": {
        "max_position_weight": 1.0, "max_gross_exposure": 1.0,
        "max_positions": 5, "stop_loss_pct": 0.0,
    },
    "aggressive": {
        "max_position_weight": 0.35,
        "max_gross_exposure": 1.00,
        "max_positions": 20,
        "stop_loss_pct": 0.0,
    },
}


class PreflightRequest(StrictRequest):
    """Everything the wizard sends before starting a run.

    Costs may arrive either as independent sides (``buy_bps``/``sell_bps``) or as
    the legacy symmetric ``commission_bps``; sending both is rejected by the fee
    parser with a 422 rather than silently preferring one.
    """

    dataset: str
    algorithms: list[str]
    auto_training: bool = False
    budget: Literal["quick", "standard", "deep"] = "standard"
    device: Literal["auto", "cpu", "cuda"] = "auto"
    preset: str = "technical"
    feature_ids: list[str] | None = None
    feature_selection: str = "auto"
    n_folds: int = 4
    horizon_bars: int = 3
    embargo_bars: int = 1
    test_fraction: float = 0.2
    risk_profile: str = "default"
    capital: str = "1000000"
    commission_bps: float | None = None
    buy_bps: str | None = None
    sell_bps: str | None = None
    slippage_bps: float | None = None
    slippage_buy_bps: str | None = None
    slippage_sell_bps: str | None = None
    graph: dict[str, Any] | None = None
    interval_min: int | None = None
    params: dict[str, Any] | None = None
    #: A research preset resolves the *limits* server-side (§5, §6). The form
    #: cannot widen them: an explicit ``risk_limits`` is checked against the
    #: preset and must not exceed it.
    research_preset: str | None = None
    active_research: bool = False
    top_k: int | None = None
    risk_limits: dict[str, Any] | None = None
    rebalance_bars: int | None = None
    min_weight_band: float | None = None


AUTO_BUDGETS = {"quick": (4096, 2, 1, 1), "standard": (32768, 3, 3, 3),
                "deep": (131072, 4, 3, 6)}
PORTFOLIO_ALGORITHMS = {"PPO", "SAC", "TD3"}


def resolve_automatic(payload: PreflightRequest) -> tuple[PreflightRequest, dict[str, Any]]:
    """One deterministic recipe for preflight and job. No held-out data inspected."""
    from ..research import features as F, graph as G
    if len(payload.algorithms) != 1:
        raise ValidationError("Выберите одну модель", code="no_algorithm")
    algorithm = payload.algorithms[0]
    interval = int(trainer_module.manifest_summary(payload.dataset)["interval_min"])
    if interval < 1:
        raise ValidationError("Некорректный интервал данных", code="invalid_interval")
    if payload.risk_profile not in RISK_PROFILES:
        raise ValidationError("Неизвестный профиль риска", code="unknown_risk_profile")
    steps, folds, seeds, trials = AUTO_BUDGETS[payload.budget]
    portfolio = algorithm in PORTFOLIO_ALGORITHMS
    # Longest return lag is at most six hours of the actual base interval.
    # These are rolling returns, not invented higher-timeframe candles.
    ids = list(F.preset_features("adaptive"))
    ids += ["rsi_14", "ema_ratio_12_26", "bb_z_20", "rel_volume_20"]
    ids += [f"ret_{n}" for n in (12, 24, 36, 72) if interval * n <= 360]
    params = {"total_timesteps": steps, "device": payload.device} if portfolio else {}
    if algorithm == "PPO":
        params["architecture"] = "hrm"
    profile = dict(RISK_PROFILES[payload.risk_profile])
    horizon = max(1, 360 // interval)
    base_graph = G.preset_graph("adaptive")
    nodes = []
    for node in base_graph.nodes:
        values = dict(node.params)
        if node.kind in ("Source", "Resample"):
            values["interval_min"] = interval
        elif node.kind == "Indicators":
            values["features"] = ids
        elif node.kind == "Label":
            values["horizon_bars"] = horizon
        nodes.append(replace(node, params=values,
                             warmup=F.warmup_of(ids) if node.warmup else node.warmup))
    graph = replace(base_graph, nodes=tuple(nodes))
    resolved = payload.model_copy(update={
        "auto_training": False, "preset": "adaptive", "feature_ids": ids,
        "feature_selection": "auto", "graph": graph.to_dict(), "research_preset": None,
        "active_research": portfolio or payload.risk_profile in ("aggressive", "concentrated"), "interval_min": interval,
        "n_folds": folds, "horizon_bars": horizon,
        "embargo_bars": 1, "test_fraction": 0.2, "params": params,
        "top_k": int(profile["max_positions"]), "risk_limits": profile,
        "rebalance_bars": 1 if portfolio else max(1, horizon // 2),
        "min_weight_band": 0.0 if portfolio else 0.03,
    })
    request = resolved.model_dump(exclude_none=True)
    for key in ("auto_training", "budget", "device"):
        request.pop(key, None)
    request.update(initial_cash=request.pop("capital"), algorithm=algorithm,
                   seeds=seeds, total_timesteps=steps, max_trials=trials, **profile)
    return resolved, request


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
                status="available" if entry.algorithm_id in available else catalog_status(entry),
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
    auto = payload.auto_training
    if auto:
        payload, _ = resolve_automatic(payload)
    facts = _dataset_facts(payload.dataset, payload.interval_min)
    profile = RISK_PROFILES.get(payload.risk_profile, RISK_PROFILES["default"])
    fee = FEES.profile_from_payload(payload.model_dump(exclude_none=True))
    # A research preset is the server's own limit set. It resolves the risk
    # numbers, the cadence and the top-K, and an explicit ``risk_limits`` may
    # only narrow them: the UI cannot widen a preset by editing a field (§5, §6).
    # ``resolve_run_limits`` is the same function the trainer and the RL handler
    # use, so the preflight describes the run that will actually happen rather
    # than the numbers the browser sent.
    preset_id = payload.research_preset
    try:
        resolved = RESEARCH_PRESETS.resolve_run_limits(
            preset_id, payload.model_dump(exclude_none=True)
        )
    except KeyError:
        resolved = {"applied": None, "notes": [], "blocked": [f"неизвестный пресет {preset_id!r}"]}
    preset_limits, preset_blockers = _resolve_preset_limits(
        preset_id, explicit=payload.risk_limits
    )
    preset_blockers = [*resolved.get("blocked", []), *preset_blockers]
    resolved_profile = dict(profile)
    resolved_profile.update(preset_limits)
    top_k = resolved.get("top_k") or payload.top_k
    result = run_preflight(
        dataset=facts,
        algorithm_ids=payload.algorithms,
        feature_selection=payload.feature_selection,
        preset=payload.preset,
        n_folds=payload.n_folds,
        horizon_bars=int(resolved.get("horizon_bars") or payload.horizon_bars),
        embargo_bars=payload.embargo_bars,
        risk_profile=payload.risk_profile,
        profile=resolved_profile,
        capital=payload.capital,
        commission_bps=float(fee.buy_bps),
        slippage_bps=float(fee.slippage_buy_bps),
        test_fraction=payload.test_fraction,
        feature_ids=payload.feature_ids,
        graph_payload=payload.graph,
        known_risk_profiles=tuple(RISK_PROFILES),
        params=payload.params,
        fee_profile=fee,
    )
    body = result.to_dict()
    body["dataset"] = facts.to_dict()
    if (payload.params or {}).get("device") == "cuda" and any(a in PORTFOLIO_ALGORITHMS for a in payload.algorithms):
        from ..research.rl import gpu_available
        if not gpu_available():
            body["ready"] = False
            body["errors"].append({"code": "gpu_unavailable", "field": "device",
                                   "message": "CUDA недоступна на сервере", "hint": "Выберите CPU или автоматически"})
    if auto:
        body["automatic"] = {"features": payload.feature_ids, "params": payload.params, "horizon_bars": payload.horizon_bars, "folds": payload.n_folds, "interval_min": payload.interval_min, "rebalance_bars": payload.rebalance_bars, "min_weight_band": payload.min_weight_band}
    if payload.research_preset:
        preset = RESEARCH_PRESETS.get_preset(payload.research_preset)
        body["research_preset"] = {
            "preset_id": payload.research_preset,
            "applied": preset is not None,
            "resolved_limits": resolved_profile,
            "top_k": top_k,
            "blockers": preset_blockers,
            "preset": preset.to_dict() if preset is not None else None,
            # What the server had to narrow to keep the preset's promise. Empty
            # means the request was already inside the limits.
            "notes": list(resolved.get("notes") or []),
        }
        if preset_blockers:
            body["ready"] = False
            existing = list(body.get("errors") or [])
            existing.extend(
                {
                    "code": "preset_limit_conflict",
                    "message": message,
                    "field": "risk_limits",
                    "hint": "Уменьшите лимит или выберите другой пресет",
                }
                for message in preset_blockers
            )
            body["errors"] = existing
    # Preflight is advisory: a not-ready config is still 200 so the wizard can
    # render every blocking error at once instead of one 422 per attempt.
    return JSONResponse(status_code=200, content=body)


def _resolve_preset_limits(
    preset_id: str | None, *, explicit: dict[str, Any] | None
) -> tuple[dict[str, Any], list[str]]:
    """Server-authoritative limits of a research preset, and any violation.

    A preset defines a ceiling. An explicit value may be lower (a tighter stop is
    always allowed) but never higher: silently accepting a wider position cap
    would let the form claim a preset it does not run.
    """
    if not preset_id:
        return {}, []
    preset = RESEARCH_PRESETS.get_preset(preset_id)
    if preset is None:
        return {}, [f"неизвестный исследовательский пресет {preset_id!r}"]
    limits = RESEARCH_PRESETS.risk_limits_of(preset)
    blockers: list[str] = []
    for key, ceiling in limits.items():
        if not isinstance(explicit, dict) or key not in explicit:
            continue
        try:
            value = float(explicit[key])
        except (TypeError, ValueError):
            blockers.append(f"{key}: ожидается число")
            continue
        if abs(value) > abs(float(ceiling)) and key != "max_positions":
            blockers.append(
                f"{key}: {value} превышает предел пресета {ceiling}"
            )
        elif key == "max_positions" and int(value) > int(ceiling):
            blockers.append(f"max_positions: {int(value)} больше {int(ceiling)}")
    return limits, blockers


def _dataset_facts(manifest_id: str, interval_min: int | None, *, cheap: bool = False) -> DatasetFacts:
    """Measure the dataset; fall back to zeros when it does not exist yet.

    ``cheap`` uses the stored manifest row instead of reading every partition.
    The dashboard endpoints (protocol, verdicts) use it on every poll; the
    preflight and the trainer keep the full measurement.
    """
    try:
        measured = (
            trainer_module.manifest_summary(manifest_id)
            if cheap
            else trainer_module.manifest_facts(manifest_id)
        )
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


class ProtocolHistoryDto(ApiModel):
    first_ts: str | None = None
    last_ts: str | None = None
    months: float
    trading_days: int
    instruments: int
    bars: int
    min_pre_holdout_months: int
    holdout_months: int
    required_months: int
    sufficient: bool
    deficit_months: float
    message: str
    next_steps: list[str] = []


class ProtocolGoalDto(ApiModel):
    metric: str
    operator: str
    threshold_fraction: float
    holdout_months: int
    timezone: str
    monthly_rate_reference: float


class ProtocolAttemptsDto(ApiModel):
    limit: int
    used: int
    remaining: int
    exhausted: bool
    attempts: list[dict[str, Any]] = []
    note: str


class ProtocolPlanDto(ApiModel):
    protocol_version: str
    title: str
    status: str
    goal: ProtocolGoalDto
    history: ProtocolHistoryDto
    protocol: dict[str, Any]
    stress: list[dict[str, Any]]
    attempts: ProtocolAttemptsDto
    limits: dict[str, Any]
    note: str


@router.get(
    "/protocol",
    response_model=ProtocolPlanDto,
    summary="Программа исследования: история, стресс и бюджет попыток",
)
def research_protocol(dataset: str | None = None) -> ProtocolPlanDto:
    """State the programme and whether the stored history can support it.

    The endpoint never evaluates a strategy: it answers "is a conclusion even
    possible on this data", counts every attempt already spent, and returns the
    stress list that a *later* evaluation must run.
    """
    facts = _dataset_facts(dataset or _latest_manifest_id() or "", None, cheap=True)
    history = P.assess_history(
        first_ts=facts.first_ts,
        last_ts=facts.last_ts,
        trading_days=_trading_days(facts),
        instruments=facts.instrument_count,
        bars=facts.bar_count,
    )
    attempts = _attempt_rows()
    plan = P.describe_plan(history=history, attempts=attempts)
    return ProtocolPlanDto(**plan)


@router.get(
    "/verdicts",
    response_model=dict,
    summary="Три вердикта по последнему результату",
)
def research_verdicts(dataset: str | None = None) -> dict[str, Any]:
    """Three separate answers about the newest measured result.

    Correctness, goal and paper readiness are never merged: a positive number
    from a broken calculation is not a pass, and an empty result is
    «Недостаточно данных», not zero return.
    """
    facts = _dataset_facts(dataset or _latest_manifest_id() or "", None, cheap=True)
    history = P.assess_history(
        first_ts=facts.first_ts,
        last_ts=facts.last_ts,
        trading_days=_trading_days(facts),
        instruments=facts.instrument_count,
        bars=facts.bar_count,
    )
    experiment = _latest_experiment()
    metrics = _test_metrics(experiment)
    attempts = P.AttemptLedger()
    for row in _attempt_rows():
        attempts.add(
            kind=str(row.get("kind") or "experiment"),
            identifier=str(row.get("id") or ""),
            status=str(row.get("status") or "unknown"),
            counted=bool(row.get("counted", True)),
        )
    return P.verdicts(
        metrics=metrics,
        history=history,
        attempts=attempts,
        gate_passed=_latest_model_gate(),
        contract_ok=True,
    )


def _latest_manifest_id() -> str | None:
    """The newest dataset that actually holds bars.

    "Newest" alone is wrong: a manifest is created *before* its download finishes
    (and a cancelled or failed download leaves an empty one behind), so ordering by
    ``created_at`` alone made the dashboard report «Недостаточно данных» over a
    full local store. Measured bar count decides; recency only breaks ties.
    """
    row = get_databases().models.query_one(
        "SELECT manifest_id FROM dataset_manifests WHERE COALESCE(bar_count, 0) > 0"
        " ORDER BY created_at DESC, bar_count DESC LIMIT 1"
    )
    if row is not None:
        return str(row["manifest_id"])
    fallback = get_databases().models.query_one(
        "SELECT manifest_id FROM dataset_manifests ORDER BY created_at DESC LIMIT 1"
    )
    return str(fallback["manifest_id"]) if fallback is not None else None


def _trading_days(facts: DatasetFacts) -> int:
    """Distinct sessions in the stored window, from the market database."""
    if not facts.first_ts or not facts.last_ts:
        return 0
    try:
        row = get_databases().market.query_one(
            "SELECT COUNT(DISTINCT day) AS days FROM bar_coverage WHERE day>=? AND day<=?",
            (str(facts.first_ts)[:10], str(facts.last_ts)[:10]),
        )
    except Exception:  # noqa: BLE001 - a missing metadata table is zero days
        return 0
    return int((row["days"] if row is not None else 0) or 0)


def _attempt_rows() -> list[dict[str, Any]]:
    """Every configuration the product has already spent, including failures."""
    db = get_databases()
    rows = db.models.query_all(
        "SELECT experiment_id, algorithm, status, config FROM experiments"
        " ORDER BY created_at DESC"
    )
    attempts: list[dict[str, Any]] = []
    for row in rows:
        status = str(row["status"] or "")
        attempts.append(
            {
                "kind": "experiment",
                "id": str(row["experiment_id"]),
                "status": status,
                # A failed run still consumed an attempt: it was looked at.
                "counted": True,
                "parameters": {"algorithm": str(row["algorithm"] or "")},
            }
        )
    screener_rows = db.models.query_all(
        "SELECT run_id, status FROM screener_runs ORDER BY created_at DESC"
    )
    for row in screener_rows:
        attempts.append(
            {
                "kind": "screener",
                "id": str(row["run_id"]),
                "status": str(row["status"] or ""),
                "counted": True,
            }
        )
    return attempts


def _latest_experiment() -> Any:
    return get_databases().models.query_one(
        "SELECT metrics, status FROM experiments WHERE status='succeeded'"
        " ORDER BY created_at DESC LIMIT 1"
    )


def _test_metrics(experiment: Any) -> dict[str, Any] | None:
    if experiment is None:
        return None
    try:
        payload = json.loads(experiment["metrics"] or "{}")
    except json.JSONDecodeError:
        return None
    test = payload.get("test")
    if not isinstance(test, dict) or test.get("available") is not True:
        return None
    metrics = test.get("metrics")
    return metrics if isinstance(metrics, dict) else None


def _latest_model_gate() -> bool | None:
    row = get_databases().models.query_one(
        "SELECT status FROM models ORDER BY created_at DESC LIMIT 1"
    )
    if row is None:
        return None
    status = str(row["status"] or "")
    if status in {"validated", "approved_paper", "paper_champion"}:
        return True
    if status in {"rejected", "candidate", "suspended"}:
        return False
    return None


def register_jobs() -> None:
    """Register the training handler (called from ``api`` startup)."""
    trainer_module.register()


__all__ = [
    "RISK_PROFILES",
    "PreflightRequest",
    "PreflightResponse",
    "ProtocolPlanDto",
    "register_jobs",
    "router",
]
