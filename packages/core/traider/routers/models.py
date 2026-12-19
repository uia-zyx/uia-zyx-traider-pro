"""Model registry, validation and approval router.

Paths::

    GET  /api/models                        -> page of models (stable ORDER BY)
    GET  /api/models/paper-champion         -> the model currently in paper trading
    GET  /api/models/{model_id}             -> one model with checkpoint summary
    POST /api/models/{model_id}/validate    -> run the promotion gate, store result
    POST /api/models/{model_id}/approvals   -> approve for PAPER only; live is refused
    POST /api/models/{model_id}/paper-champion -> promote to paper champion
    POST /api/models/{model_id}/suspend     -> suspend with a mandatory reason

Safety model (deliberate, not a stub):

* **live approval is always refused** with a 403 ``live_trading_forbidden`` and a
  Russian explanation — this build has no live trading path, so approving it
  would be a lie;
* paper approval requires the model to pass the validation gate; the audit row
  is recorded in ``model_approvals`` with optional actor/reason (the UI has no
  signing fields, so the server fills neutral defaults);
* exactly one paper champion exists at a time; promotion demotes the previous
  one in the same transaction.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from ..db import get_databases
from ..dto import ApiModel, StrictRequest
from ..errors import (
    ConflictError,
    FieldError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from ..timeutil import utc_now_iso

router = APIRouter(prefix="/api/models", tags=["models"])

#: Minimum metrics a candidate must show before paper approval is allowed.
#:
#: Tightened after the 16.12.2026 audit: four folds (not two), an artifact that
#: actually loads (not just "a checkpoint key exists"), a positive out-of-sample
#: result *relative to the fixed baselines of the same window*, and a drawdown
#: floor that a doubling strategy cannot satisfy by luck. The old numbers let
#: TD3 reach ``validated`` with a negative test and four Ridge models reach
#: ``approved_paper`` without ever beating cash.
PAPER_GATE = {
    "min_folds": 4,
    "max_drawdown_floor": -0.35,
    "min_spearman": -1.0,
    "min_test_net_pnl_pct": 0.0,
    "require_positive_test": True,
    # The candidate must beat the *stored* cash baseline of its own test window,
    # and must be no worse than the best active baseline minus a tolerance. A
    # model that merely avoids losing is not an improvement over holding cash.
    "require_beat_cash": True,
    "max_gap_to_best_baseline": 0.0,
    # An artifact whose reload check failed cannot be deployed, whatever its
    # metrics say: the numbers were produced by weights nobody can restore.
    "require_loadable_artifact": True,
}


class CheckpointSummaryDto(ApiModel):
    kind: str
    has_weights: bool
    features: list[str] = []
    dataset_hash: str = ""
    graph_hash: str = ""
    scaler_id: str = ""
    note: str = ""


class ModelMetricsDto(ApiModel):
    cv: dict[str, Any] = {}
    test: dict[str, Any] = {}
    benchmarks: dict[str, Any] = {}


class ModelDto(ApiModel):
    model_id: str
    experiment_id: str | None = None
    name: str
    algorithm: str
    dataset: str
    status: str
    checkpoint_kind: str
    metrics: ModelMetricsDto
    config: dict[str, Any]
    checkpoint: CheckpointSummaryDto
    created_at: str
    updated_at: str
    approvals: list[dict[str, Any]] = []
    warnings: list[str] = []


class ModelListDto(ApiModel):
    items: list[ModelDto]
    next_cursor: str | None = None
    total: int


class GateCheckDto(ApiModel):
    name: str
    passed: bool
    detail: str


class ValidationResultDto(ApiModel):
    model_id: str
    passed: bool
    checks: list[GateCheckDto]
    blockers: list[str]
    warnings: list[str]
    validated_at: str
    note: str


class ApprovalRequest(StrictRequest):
    kind: str = "paper"
    # Audit fields stay optional: the product has no signing UI, so approval is
    # one click and the server records a neutral actor plus an automatic reason.
    reason: str | None = None
    actor: str | None = None


class ApprovalDto(ApiModel):
    approval_id: str
    model_id: str
    kind: str
    actor: str
    reason: str
    approved: bool
    created_at: str


class ChampionDto(ApiModel):
    model_id: str | None = None
    name: str | None = None
    algorithm: str | None = None
    since: str | None = None
    metrics: ModelMetricsDto | None = None
    note: str = ""


class SuspendRequest(StrictRequest):
    reason: str


class SuspendDto(ApiModel):
    model_id: str
    status: str
    reason: str
    suspended_at: str


def _row_to_model(row: Any, *, approvals: list[dict[str, Any]] | None = None) -> ModelDto:
    data = dict(row)
    metrics_payload = _json_dict(data.get("metrics"))
    checkpoint_payload = _json_dict(data.get("checkpoint"))
    warnings: list[str] = []
    from ..research.registry import RETIRED_ALGORITHMS
    if data["algorithm"] in RETIRED_ALGORITHMS:
        warnings.append(RETIRED_ALGORITHMS[data["algorithm"]])
    if str(data.get("checkpoint_kind")) == "warm_restart":
        warnings.append(
            "Точное восстановление невозможно: модель помечена как warm_restart и требует переобучения"
        )
    return ModelDto(
        model_id=str(data["model_id"]),
        experiment_id=data.get("experiment_id"),
        name=str(data["name"]),
        algorithm=str(data["algorithm"]),
        dataset=str(data.get("dataset") or ""),
        status="archived" if data["algorithm"] in RETIRED_ALGORITHMS else str(data.get("status") or "candidate"),
        checkpoint_kind=str(data.get("checkpoint_kind") or "exact"),
        metrics=ModelMetricsDto(
            cv=_json_dict(metrics_payload.get("cv")),
            test=_json_dict(metrics_payload.get("test")),
            benchmarks=_json_dict(metrics_payload.get("benchmarks")),
        ),
        config=_json_dict(data.get("config")),
        checkpoint=CheckpointSummaryDto(
            kind=str(checkpoint_payload.get("kind") or data.get("checkpoint_kind") or "unknown"),
            has_weights=bool(checkpoint_payload.get("weights") or checkpoint_payload.get("params")),
            features=[str(item) for item in checkpoint_payload.get("features") or ()],
            dataset_hash=str(checkpoint_payload.get("dataset_hash") or ""),
            graph_hash=str(checkpoint_payload.get("graph_hash") or ""),
            scaler_id=str(checkpoint_payload.get("scaler_id") or ""),
            note=str(checkpoint_payload.get("note") or ""),
        ),
        created_at=str(data["created_at"]),
        updated_at=str(data["updated_at"]),
        approvals=approvals or [],
        warnings=warnings,
    )


@router.get("", response_model=ModelListDto, summary="Реестр моделей")
def models_index(
    status: str | None = Query(default=None, description="Фильтр по статусу"),
    limit: int = Query(default=50, ge=1, le=200, description="Размер страницы"),
    cursor: str | None = Query(default=None, description="Курсор следующей страницы"),
) -> ModelListDto:
    offset = _offset(cursor)
    db = get_databases().models
    from ..research.registry import RETIRED_ALGORITHMS
    retired=tuple(RETIRED_ALGORITHMS)
    marks=",".join("?" for _ in retired)
    where = f"WHERE algorithm IN ({marks})" if status=="archived" else f"WHERE status=? AND algorithm NOT IN ({marks})" if status else ""
    params: tuple[Any, ...] = retired if status=="archived" else (status,*retired) if status else ()
    total = int(db.scalar(f"SELECT COUNT(*) FROM models {where}", params) or 0)
    rows = db.query_all(
        f"SELECT * FROM models {where} ORDER BY created_at DESC, model_id DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    items = [_row_to_model(row, approvals=_approvals_for(str(row["model_id"]))) for row in rows]
    next_cursor = str(offset + limit) if offset + limit < total else None
    return ModelListDto(items=items, next_cursor=next_cursor, total=total)


@router.get(
    "/paper-champion",
    response_model=ChampionDto,
    summary="Модель, торгующая на бумаге",
)
def paper_champion() -> ChampionDto:
    """The single model approved for paper trading, if any."""
    db = get_databases().models
    from ..research.registry import RETIRED_ALGORITHMS
    retired=tuple(RETIRED_ALGORITHMS)
    marks=",".join("?" for _ in retired)
    row = db.query_one(
        f"SELECT * FROM models WHERE status='paper_champion' AND algorithm NOT IN ({marks}) ORDER BY updated_at DESC LIMIT 1", retired
    )
    if row is None:
        return ChampionDto(
            note=(
                "Бумажный чемпион не назначен: ни одна модель не прошла валидацию и "
                "одобрение для paper-торговли"
            )
        )
    data = dict(row)
    metrics_payload = _json_dict(data.get("metrics"))
    return ChampionDto(
        model_id=str(data["model_id"]),
        name=str(data["name"]),
        algorithm=str(data["algorithm"]),
        since=str(data.get("updated_at") or ""),
        metrics=ModelMetricsDto(
            cv=_json_dict(metrics_payload.get("cv")),
            test=_json_dict(metrics_payload.get("test")),
            benchmarks=_json_dict(metrics_payload.get("benchmarks")),
        ),
        note="Только бумажная торговля: живой контур в этой сборке отсутствует",
    )


@router.get(
    "/{model_id}",
    response_model=ModelDto,
    summary="Карточка модели",
    responses={404: {"description": "Модель не найдена"}},
)
def model_detail(model_id: str) -> ModelDto:
    row = _load_model(model_id)
    return _row_to_model(row, approvals=_approvals_for(model_id))


@router.post(
    "/{model_id}/validate",
    response_model=ValidationResultDto,
    summary="Проверить модель перед продвижением",
    responses={404: {"description": "Модель не найдена"}},
)
def validate_model(model_id: str) -> ValidationResultDto:
    """Run the promotion gate and persist the verdict in the model status.

    The gate uses metrics that were already measured during training; it never
    re-fits a model and never invents a validation number.
    """
    row = _load_model(model_id)
    data = dict(row)
    metrics = _json_dict(data.get("metrics"))
    cv = _json_dict(metrics.get("cv"))
    test = _json_dict(metrics.get("test"))
    checks: list[GateCheckDto] = []
    blockers: list[str] = []
    warnings: list[str] = []
    from ..research.registry import RETIRED_ALGORITHMS
    if data["algorithm"] in RETIRED_ALGORITHMS:
        blockers.append(RETIRED_ALGORITHMS[data["algorithm"]])

    fold_count = int(cv.get("fold_count") or 0)
    checks.append(
        GateCheckDto(
            name="folds",
            passed=fold_count >= PAPER_GATE["min_folds"],
            detail=f"{fold_count} фолдов (нужно >= {PAPER_GATE['min_folds']})",
        )
    )
    if fold_count < PAPER_GATE["min_folds"]:
        blockers.append("Слишком мало фолдов: метрики недостаточно надёжны для продвижения")

    activity = _as_float(cv.get("active_run_fraction"))
    if activity is not None:
        active_ok = activity >= 1.0
        checks.append(GateCheckDto(name="activity_consistency", passed=active_ok,
                                   detail=f"Исполнения на {activity:.0%} проверок"))
        if not active_ok:
            blockers.append("Не все проверочные запуски совершили сделки")
    # RL aggregates report the worst fold as ``max_drawdown_worst``; supervised
    # runs report ``max_drawdown``. Both describe the same risk gate.
    drawdown = float(
        cv.get("max_drawdown_worst")
        if cv.get("max_drawdown_worst") is not None
        else cv.get("max_drawdown") or 0.0
    )
    drawdown_ok = drawdown >= PAPER_GATE["max_drawdown_floor"]
    checks.append(
        GateCheckDto(
            name="max_drawdown",
            passed=drawdown_ok,
            detail=f"{drawdown:.2%} (не хуже {PAPER_GATE['max_drawdown_floor']:.0%})",
        )
    )
    if not drawdown_ok:
        blockers.append("Просадка превышает допустимый предел")

    if test.get("available") is False:
        warnings.append("Отложенная выборка не оценивалась: метрики test отсутствуют")
    test_metrics = _test_metrics_of(test)
    if test_metrics:
        fills = _as_float(test_metrics.get("trade_count"))
        if fills is not None and fills <= 0:
            checks.append(GateCheckDto(name="test_activity", passed=False, detail="На тесте нет исполнений"))
            blockers.append("Торговая способность на отложенной выборке не подтверждена")
        net_pnl_pct = _as_float(test_metrics.get("net_pnl_pct"))
        positive = net_pnl_pct is not None and net_pnl_pct > PAPER_GATE["min_test_net_pnl_pct"]
        checks.append(
            GateCheckDto(
                name="held_out_test",
                passed=positive,
                detail=(
                    f"net PnL на отложенной выборке {net_pnl_pct:+.4%} "
                    f"(нужно больше {PAPER_GATE['min_test_net_pnl_pct']:.2%})"
                    if net_pnl_pct is not None
                    else "метрика net PnL отложенной выборки отсутствует"
                ),
            )
        )
        if not positive:
            blockers.append(
                "Отложенная выборка не даёт положительного результата: "
                "допуск к paper-торговле запрещён"
            )
        benchmarks = _json_dict(metrics.get("benchmarks"))
        cash = _json_dict(benchmarks.get("cash"))
        cash_return = _as_float(cash.get("net_pnl_pct"))
        if cash_return is not None and net_pnl_pct is not None:
            beats_cash = net_pnl_pct > cash_return
            checks.append(
                GateCheckDto(
                    name="beats_cash",
                    passed=beats_cash,
                    detail=(
                        f"модель {net_pnl_pct:+.4%} против денег {cash_return:+.4%}"
                    ),
                )
            )
            if not beats_cash:
                blockers.append("Модель не превышает результат свободных денег")
        # Beating cash alone is a low bar: cash returns zero. A candidate that
        # loses to equal weights or momentum on the *same* window has not shown
        # an edge over a strategy a user could run without it.
        active_returns: dict[str, float] = {}
        for name in ("equal", "momentum"):
            value = _as_float(_json_dict(benchmarks.get(name)).get("net_pnl_pct"))
            if value is not None:
                active_returns[name] = value
        if active_returns and net_pnl_pct is not None:
            best_name, best_value = max(active_returns.items(), key=lambda pair: pair[1])
            tolerance = float(PAPER_GATE["max_gap_to_best_baseline"])
            ahead = net_pnl_pct >= best_value - tolerance
            checks.append(
                GateCheckDto(
                    name="beats_active_baseline",
                    passed=ahead,
                    detail=(
                        f"модель {net_pnl_pct:+.4%} против лучшего активного "
                        f"ориентира «{best_name}» {best_value:+.4%}"
                    ),
                )
            )
            if not ahead:
                blockers.append(
                    f"Модель хуже активного ориентира «{best_name}» на том же окне: "
                    "преимущества над простой стратегией не показано"
                )
    else:
        # No held-out evaluation must block promotion, not merely warn: a
        # candidate with an empty test cannot be shown to work.
        checks.append(
            GateCheckDto(
                name="held_out_test",
                passed=False,
                detail="отложенная выборка отсутствует",
            )
        )
        blockers.append("Нет оценки на отложенной выборке: допуск невозможен")
    checkpoint_kind = str(data.get("checkpoint_kind") or "exact")
    # ``inference_artifact`` is a *loadable* SB3 archive whose SHA-256 is in the
    # checkpoint, and the trainer already reloaded it in a fresh object. It is
    # therefore a stronger claim than ``exact`` for a JSON round-trip and must
    # not be reported as "requires retraining".
    loadable = checkpoint_kind in {"exact", "inference_artifact"}
    checks.append(
        GateCheckDto(
            name="checkpoint",
            passed=loadable,
            detail=(
                "артефакт загружается и выдаёт предсказания"
                if checkpoint_kind == "inference_artifact"
                else "точное восстановление подтверждено"
                if checkpoint_kind == "exact"
                else "warm_restart: модель требует переобучения, восстановление не гарантировано"
            ),
        )
    )
    if not loadable:
        warnings.append(
            "Чекпойнт warm_restart: развёртывание потребует переобучения на тех же данных"
        )
    if checkpoint_kind == "inference_artifact":
        load_check = _json_dict(_json_dict(data.get("checkpoint")).get("load_check"))
        if load_check.get("loaded") is not True:
            blockers.append("Артефакт политики не прошёл проверку загрузки")

    passed = not blockers
    now = utc_now_iso()
    new_status = "validated" if passed else "rejected"
    db = get_databases().models
    with db.transaction() as tx:
        tx.execute(
            "UPDATE models SET status=?, updated_at=? WHERE model_id=?",
            (new_status, now, model_id),
        )
    return ValidationResultDto(
        model_id=model_id,
        passed=passed,
        checks=checks,
        blockers=blockers,
        warnings=warnings,
        validated_at=now,
        note=(
            "Валидация использует метрики, измеренные при обучении; "
            "она не переобучает модель и не подменяет числа"
        ),
    )


@router.post(
    "/{model_id}/approvals",
    status_code=201,
    response_model=ApprovalDto,
    summary="Одобрить модель (только paper; live запрещён)",
    responses={
        403: {"description": "Живая торговля в этой сборке запрещена"},
        404: {"description": "Модель не найдена"},
        409: {"description": "Модель не прошла валидацию"},
    },
)
def approve_model(
    model_id: str,
    payload: ApprovalRequest,
) -> JSONResponse:
    """Approve paper trading only; live approval is refused by design."""
    if payload.kind != "paper":
        raise ForbiddenError(
            "Живая торговля в этой сборке недоступна: одобрить модель для live нельзя",
            code="live_trading_forbidden",
            details={
                "requested_kind": payload.kind,
                "allowed_kinds": ["paper"],
                "rationale": (
                    "Контур live не реализован; одобрение создало бы ложное впечатление "
                    "готовности к реальным сделкам"
                ),
            },
        )
    reason = (payload.reason or "").strip() or "Допуск к виртуальной торговле"
    actor = (payload.actor or "").strip() or "local-operator"
    row = _load_model(model_id)
    from ..research.registry import require_active_algorithm
    require_active_algorithm(str(row["algorithm"]))
    status = str(row["status"])
    # ``candidate`` used to be admissible here, so a model could reach
    # ``approved_paper`` without ever passing the gate. Approval now requires the
    # gate to have run and to have set the status to ``validated``.
    if status not in {"validated", "approved_paper", "paper_champion"}:
        raise ConflictError(
            f"модель в статусе {status} нельзя одобрить: сначала пройдите валидацию "
            "POST /api/models/{model_id}/validate",
            code="model_not_validated",
            details={"status": status, "required": "validated"},
        )
    approval_id = f"apr_{utc_now_iso().replace(':', '').replace('-', '')[:14]}_{model_id[-6:]}"
    now = utc_now_iso()
    db = get_databases().models
    with db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO model_approvals(approval_id, model_id, kind, actor, reason, approved,
                                        created_at)
            VALUES(?,?,?,?,?,?,?)
            """,
            (approval_id, model_id, "paper", actor, reason, 1, now),
        )
        if str(row["status"]) != "paper_champion":
            tx.execute(
                "UPDATE models SET status=?, updated_at=? WHERE model_id=?",
                ("approved_paper", now, model_id),
            )
    dto = ApprovalDto(
        approval_id=approval_id,
        model_id=model_id,
        kind="paper",
        actor=actor,
        reason=reason,
        approved=True,
        created_at=now,
    )
    return JSONResponse(status_code=201, content=dto.model_dump(mode="json"))
@router.post(
    "/{model_id}/paper-champion",
    response_model=ChampionDto,
    summary="Назначить модель бумажным чемпионом",
    responses={
        404: {"description": "Модель не найдена"},
        409: {"description": "Модель не одобрена для paper-торговли"},
    },
)
def promote_paper_champion(model_id: str) -> ChampionDto:
    """Atomically demote the previous champion and promote this model."""
    row = _load_model(model_id)
    from ..research.registry import require_active_algorithm
    require_active_algorithm(str(row["algorithm"]))
    status = str(row["status"])
    if status not in {"approved_paper", "paper_champion"}:
        raise ConflictError(
            "чемпионом может стать только модель, одобренная для paper-торговли",
            code="model_not_approved",
            details={"status": status, "required": "approved_paper"},
        )
    now = utc_now_iso()
    db = get_databases().models
    with db.transaction() as tx:
        tx.execute(
            "UPDATE models SET status=?, updated_at=? WHERE status=? AND model_id<>?",
            ("approved_paper", now, "paper_champion", model_id),
        )
        tx.execute(
            "UPDATE models SET status=?, updated_at=? WHERE model_id=?",
            ("paper_champion", now, model_id),
        )
    data = dict(row)
    metrics_payload = _json_dict(data.get("metrics"))
    return ChampionDto(
        model_id=model_id,
        name=str(data["name"]),
        algorithm=str(data["algorithm"]),
        since=now,
        metrics=ModelMetricsDto(
            cv=_json_dict(metrics_payload.get("cv")),
            test=_json_dict(metrics_payload.get("test")),
            benchmarks=_json_dict(metrics_payload.get("benchmarks")),
        ),
        note="Только бумажная торговля: живые ордера не отправляются",
    )


@router.post(
    "/{model_id}/suspend",
    response_model=SuspendDto,
    summary="Приостановить модель (нужна причина)",
    responses={
        404: {"description": "Модель не найдена"},
        422: {"description": "Причина не указана"},
    },
)
def suspend_model(model_id: str, payload: SuspendRequest) -> SuspendDto:
    """Suspend a model; an empty reason is a validation error, never a default."""
    reason = payload.reason.strip()
    if not reason:
        raise ValidationError(
            "приостановка модели требует причины",
            code="reason_required",
            field_errors=[FieldError(field="reason", message="required", code="required")],
        )
    _load_model(model_id)
    now = utc_now_iso()
    db = get_databases().models
    with db.transaction() as tx:
        tx.execute(
            "UPDATE models SET status=?, updated_at=? WHERE model_id=?",
            ("suspended", now, model_id),
        )
        tx.execute(
            """
            INSERT INTO model_approvals(approval_id, model_id, kind, actor, reason, approved,
                                        created_at)
            VALUES(?,?,?,?,?,?,?)
            """,
            (f"apr_suspend_{model_id[-8:]}", model_id, "suspend", "local-operator", reason, 0, now),
        )
    return SuspendDto(model_id=model_id, status="suspended", reason=reason, suspended_at=now)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_model(model_id: str) -> Any:
    row = get_databases().models.query_one("SELECT * FROM models WHERE model_id=?", (model_id,))
    if row is None:
        raise NotFoundError(
            f"модель {model_id} не найдена",
            code="model_not_found",
            details={"model_id": model_id},
        )
    return row


def _approvals_for(model_id: str) -> list[dict[str, Any]]:
    rows = get_databases().models.query_all(
        "SELECT kind, actor, reason, approved, created_at FROM model_approvals"
        " WHERE model_id=? ORDER BY created_at DESC",
        (model_id,),
    )
    return [
        {
            "kind": str(row["kind"]),
            "actor": str(row["actor"]),
            "reason": str(row["reason"]),
            "approved": bool(row["approved"]),
            "created_at": str(row["created_at"]),
        }
        for row in rows
    ]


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


def _test_metrics_of(test: dict[str, Any]) -> dict[str, Any]:
    """Held-out metrics in either persisted shape, and never a false positive.

    A run stores ``{"available": bool, "metrics": {...}}``; older rows store the
    metrics directly. ``available: false`` must yield an empty mapping even when a
    stray ``metrics`` key exists, otherwise a missing test would look evaluated.
    """
    if test.get("available") is False:
        return {}
    if isinstance(test.get("metrics"), dict):
        return _json_dict(test.get("metrics"))
    if test.get("available") is True:
        return {}
    return _json_dict(test)


def _as_float(value: Any) -> float | None:
    """A metric as a float, or ``None`` when it is absent or not a number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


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
    "PAPER_GATE",
    "ApprovalRequest",
    "ModelDto",
    "ModelListDto",
    "SuspendRequest",
    "ValidationResultDto",
    "router",
]
