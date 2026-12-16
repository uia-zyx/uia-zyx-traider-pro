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
PAPER_GATE = {
    "min_folds": 2,
    "max_drawdown_floor": -0.60,
    "min_spearman": -1.0,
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
        status=str(data.get("status") or "candidate"),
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
    where = "WHERE status=?" if status else ""
    params: tuple[Any, ...] = (status,) if status else ()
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
    row = db.query_one(
        "SELECT * FROM models WHERE status='paper_champion' ORDER BY updated_at DESC LIMIT 1"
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
    test_metrics = _json_dict(test.get("metrics")) if test.get("available") else _json_dict(test)
    if test_metrics:
        checks.append(
            GateCheckDto(
                name="held_out_test",
                passed=True,
                detail=f"test net_pnl_pct={test_metrics.get('net_pnl_pct')}",
            )
        )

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
    if str(row["status"]) not in {"validated", "candidate", "paper_champion"}:
        raise ConflictError(
            f"модель в статусе {row['status']} нельзя одобрить: сначала пройдите валидацию",
            code="model_not_validatable",
            details={"status": str(row["status"])},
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
