"""Deployment lifecycle and decision intake.

A deployment is the wiring of *model → universe → account → risk profile*. It
never runs a worker by itself: ``runtime`` always reports
``"automatic_worker": false`` and a heartbeat is expert diagnostics only, so the
UI cannot imply that a process is trading on the user's behalf.

Lifecycle (only these transitions are legal, anything else is 409)::

    draft -> validated -> running -> paused -> stopped
                       \\-> stopped        \\-> (paused -> running)
              draft/validated/paused/running -> stopped (any time)

``decisions`` converts a batch of model decisions into **outbox intents**; it
never places an order and never applies a fill.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final

from ..db import get_databases
from ..errors import ConflictError, NotFoundError, ValidationError
from ..ids import deployment_id as new_deployment_id
from ..timeutil import utc_now_iso
from .accounts import get_row
from .ledger import ZERO, as_decimal
from .outbox import IntentRequest, create_intent
from .risk import load_profile

DEPLOYMENT_STATUSES: Final[tuple[str, ...]] = (
    "draft",
    "validated",
    "running",
    "paused",
    "stopped",
)

LEGAL_DEPLOYMENT_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "draft": frozenset({"validated", "stopped"}),
    "validated": frozenset({"running", "stopped"}),
    "running": frozenset({"paused", "stopped"}),
    "paused": frozenset({"running", "stopped"}),
    "stopped": frozenset(),
}

AUTOMATIC_WORKER: Final[bool] = False

RUNTIME_NOTE: Final[str] = (
    "Автоматического воркера нет: развёртывание не запускает торговлю само. "
    "Решения принимаются внешним экспертом и попадают в outbox как намерения, "
    "а не как заявки брокеру."
)


@dataclass(slots=True)
class DeploymentView:
    deployment_id: str
    name: str
    model_id: str
    account_id: str | None
    universe_id: str | None
    status: str
    config: dict[str, Any]
    risk_profile_id: str | None
    last_heartbeat: str | None
    runtime: dict[str, Any]
    created_at: str
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "deployment_id": self.deployment_id,
            "name": self.name,
            "model_id": self.model_id,
            "account_id": self.account_id,
            "universe_id": self.universe_id,
            "status": self.status,
            "config": self.config,
            "risk_profile_id": self.risk_profile_id,
            "last_heartbeat": self.last_heartbeat,
            "runtime": self.runtime,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _view(row: sqlite3.Row) -> DeploymentView:
    return DeploymentView(
        deployment_id=str(row["deployment_id"]),
        name=str(row["name"]),
        model_id=str(row["model_id"]),
        account_id=None if row["account_id"] is None else str(row["account_id"]),
        universe_id=None if row["universe_id"] is None else str(row["universe_id"]),
        status=str(row["status"]),
        config=_json_dict(row["config"]),
        risk_profile_id=None if row["risk_profile_id"] is None else str(row["risk_profile_id"]),
        last_heartbeat=None if row["last_heartbeat"] is None else str(row["last_heartbeat"]),
        runtime=_json_dict(row["runtime"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def get_deployment(deployment_id: str, *, tx: sqlite3.Connection | None = None) -> DeploymentView:
    conn = tx if tx is not None else get_databases().models.conn
    row = conn.execute(
        "SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(
            f"развёртывание {deployment_id} не найдено", code="deployment_not_found"
        )
    return _view(row)


def list_deployments(
    *, status: str | None = None, limit: int = 50, offset: int = 0
) -> tuple[list[DeploymentView], int]:
    db = get_databases().models
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        if status not in DEPLOYMENT_STATUSES:
            raise ValidationError(
                f"неизвестный статус развёртывания: {status}", code="invalid_deployment_status"
            )
        clauses.append("status=?")
        params.append(status)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.query_all(
        f"SELECT * FROM deployments{where}"
        " ORDER BY created_at DESC, deployment_id DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    total = int(db.scalar(f"SELECT COUNT(*) FROM deployments{where}", tuple(params)) or 0)
    return [_view(row) for row in rows], total


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ValidationReport:
    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    model: dict[str, Any] | None = None
    universe: dict[str, Any] | None = None
    account: dict[str, Any] | None = None
    risk_profile: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "checks": [dict(check) for check in self.checks],
            "model": self.model,
            "universe": self.universe,
            "account": self.account,
            "risk_profile": self.risk_profile,
            "note": RUNTIME_NOTE,
        }


def validate_deployment(
    *,
    model_id: str,
    universe_id: str | None = None,
    account_id: str | None = None,
    risk_profile_id: str | None = None,
) -> ValidationReport:
    """Check the four dependencies; report every problem, never guess."""
    report = ValidationReport(valid=False)

    def check(name: str, ok: bool, detail: str) -> None:
        report.checks.append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            report.errors.append(detail)

    models_db = get_databases().models

    # -- model --------------------------------------------------------------
    if not model_id.strip():
        check("model", False, "модель не выбрана")
    else:
        row = models_db.query_one("SELECT * FROM models WHERE model_id=?", (model_id,))
        if row is None:
            check("model", False, f"модель {model_id} не найдена")
        else:
            from ..research.registry import RETIRED_ALGORITHMS
            if row["algorithm"] in RETIRED_ALGORITHMS:
                check("algorithm",False,RETIRED_ALGORITHMS[row["algorithm"]])
            report.model = {
                "model_id": str(row["model_id"]),
                "name": str(row["name"]),
                "algorithm": str(row["algorithm"]),
                "status": str(row["status"]),
                "dataset": str(row["dataset"]),
                "checkpoint_kind": str(row["checkpoint_kind"]),
            }
            approval = models_db.query_one(
                """
                SELECT approved, kind, actor, created_at FROM model_approvals
                WHERE model_id=? AND kind='paper' ORDER BY created_at DESC LIMIT 1
                """,
                (model_id,),
            )
            approved = approval is not None and bool(approval["approved"])
            if not approved:
                check(
                    "model_approval",
                    False,
                    "модель не одобрена для виртуальной торговли (нет paper-approval)",
                )
            else:
                check(
                    "model_approval",
                    True,
                    f"paper-approval от {approval['actor']} ({approval['created_at']})",
                )
            if str(row["status"]) not in {"approved", "ready", "validated", "candidate"}:
                report.warnings.append(
                    f"статус модели «{row['status']}» не является торговым"
                )

    # -- universe -----------------------------------------------------------
    if universe_id:
        universe = models_db.query_one(
            "SELECT * FROM instrument_universes WHERE universe_id=?", (universe_id,)
        )
        if universe is None:
            check("universe", False, f"вселенная {universe_id} не найдена")
        else:
            members = _json_list(universe["members"])
            size = int(universe["size"])
            report.universe = {
                "universe_id": str(universe["universe_id"]),
                "name": str(universe["name"]),
                "as_of": str(universe["as_of"]),
                "size": size,
                "k_candidates": int(universe["k_candidates"]),
            }
            if size <= 0:
                check("universe", False, "вселенная пуста")
            else:
                check("universe", True, f"вселенная {universe['name']}: {size} инструментов")
            if not members:
                report.warnings.append("состав вселенной не сохранён в members")
    else:
        report.warnings.append(
            "вселенная не указана: развёртывание не ограничивает набор инструментов"
        )

    # -- account ------------------------------------------------------------
    if account_id:
        try:
            account = get_row(account_id)
        except NotFoundError:
            check("account", False, f"счёт {account_id} не найден")
        else:
            mode = str(account["mode"])
            report.account = {
                "account_id": str(account["account_id"]),
                "name": str(account["name"]),
                "kind": str(account["kind"]),
                "mode": mode,
                "status": str(account["status"]),
                "risk_profile_id": str(account["risk_profile_id"]),
            }
            if mode == "live":
                check("account", False, "реальный режим закрыт до подтверждения API БКС")
            elif str(account["kind"]) != "paper":
                check("account", False, "развёртывание привязывается к виртуальному счёту")
            else:
                check("account", True, f"виртуальный счёт «{account['name']}»")
    else:
        report.warnings.append("счёт не указан: развёртывание не сможет исполняться")

    # -- risk profile -------------------------------------------------------
    effective_profile = risk_profile_id
    if not effective_profile and account_id:
        try:
            effective_profile = str(get_row(account_id)["risk_profile_id"])
        except NotFoundError:
            effective_profile = None
    if effective_profile:
        try:
            limits = load_profile(effective_profile)
        except NotFoundError:
            check("risk_profile", False, f"профиль риска {effective_profile} не найден")
        else:
            report.risk_profile = limits.as_dict()
            check(
                "risk_profile",
                True,
                f"профиль «{effective_profile}» (версия {limits.version})",
            )
    else:
        check("risk_profile", False, "профиль риска не определён")

    report.valid = not report.errors
    return report


# ---------------------------------------------------------------------------
# Create / lifecycle
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CreateDeploymentRequest:
    name: str
    model_id: str
    account_id: str | None = None
    universe_id: str | None = None
    risk_profile_id: str | None = None
    config: dict[str, Any] = field(default_factory=dict)


def create_deployment(request: CreateDeploymentRequest) -> DeploymentView:
    """Create a deployment in ``draft``. Validation is a separate, explicit step."""
    if not request.name.strip():
        raise ValidationError("название развёртывания обязательно", code="invalid_name")
    if not request.model_id.strip():
        raise ValidationError("model_id обязателен", code="invalid_model_id")
    models_db = get_databases().models
    if models_db.query_one(
        "SELECT 1 FROM models WHERE model_id=?", (request.model_id.strip(),)
    ) is None:
        raise ValidationError(
            f"модель {request.model_id} не найдена", code="model_not_found"
        )
    if request.account_id:
        account = get_row(request.account_id)
        if str(account["mode"]) == "live":
            raise ValidationError(
                "реальный режим закрыт до подтверждения официального API БКС",
                code="live_disabled",
            )
    if request.risk_profile_id:
        load_profile(request.risk_profile_id)

    identifier = new_deployment_id()
    now = utc_now_iso()
    runtime = {
        "automatic_worker": AUTOMATIC_WORKER,
        "note": RUNTIME_NOTE,
        "heartbeats": 0,
        "decisions_received": 0,
        "intents_created": 0,
        "started_at": None,
        "paused_at": None,
        "stopped_at": None,
    }
    with models_db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO deployments(deployment_id, name, model_id, account_id, universe_id,
                                    status, config, risk_profile_id, last_heartbeat, runtime,
                                    created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                identifier,
                request.name.strip(),
                request.model_id.strip(),
                request.account_id,
                request.universe_id,
                "draft",
                json.dumps(request.config, ensure_ascii=False),
                request.risk_profile_id,
                None,
                json.dumps(runtime, ensure_ascii=False),
                now,
                now,
            ),
        )
    return get_deployment(identifier)


def assert_deployment_transition(current: str, target: str) -> None:
    if current not in LEGAL_DEPLOYMENT_TRANSITIONS:
        raise ValidationError(
            f"неизвестный статус развёртывания: {current}", code="invalid_deployment_status"
        )
    if target not in DEPLOYMENT_STATUSES:
        raise ValidationError(
            f"неизвестный статус развёртывания: {target}", code="invalid_deployment_status"
        )
    if target not in LEGAL_DEPLOYMENT_TRANSITIONS[current]:
        raise ConflictError(
            f"недопустимый переход развёртывания: {current} → {target}",
            code="illegal_transition",
            details={"from": current, "to": target},
        )


def _update_runtime(
    tx: sqlite3.Connection, deployment_id: str, runtime: dict[str, Any], now: str
) -> None:
    tx.execute(
        "UPDATE deployments SET runtime=?, updated_at=? WHERE deployment_id=?",
        (json.dumps(runtime, ensure_ascii=False), now, deployment_id),
    )


def validate_and_advance(deployment_id: str) -> DeploymentView:
    """Run validation and move ``draft → validated`` when it passes."""
    deployment = get_deployment(deployment_id)
    if deployment.status not in {"draft"}:
        raise ConflictError(
            f"проверка доступна только в статусе draft (текущий: {deployment.status})",
            code="illegal_transition",
            details={"status": deployment.status},
        )
    report = validate_deployment(
        model_id=deployment.model_id,
        universe_id=deployment.universe_id,
        account_id=deployment.account_id,
        risk_profile_id=deployment.risk_profile_id,
    )
    now = utc_now_iso()
    runtime = dict(deployment.runtime)
    runtime["validation"] = report.as_dict()
    if not report.valid:
        models_db = get_databases().models
        with models_db.transaction() as tx:
            _update_runtime(tx, deployment_id, runtime, now)
        raise ValidationError(
            "развёртывание не прошло проверку: " + "; ".join(report.errors),
            code="deployment_invalid",
            details={"report": report.as_dict()},
        )
    assert_deployment_transition(deployment.status, "validated")
    with get_databases().models.transaction() as tx:
        tx.execute(
            "UPDATE deployments SET status='validated', runtime=?, updated_at=?"
            " WHERE deployment_id=?",
            (json.dumps(runtime, ensure_ascii=False), now, deployment_id),
        )
    return get_deployment(deployment_id)


def start(deployment_id: str) -> DeploymentView:
    """``validated → running``. Does not spawn a worker; says so in ``runtime``."""
    deployment = get_deployment(deployment_id)
    assert_deployment_transition(deployment.status, "running")
    report = validate_deployment(
        model_id=deployment.model_id,
        universe_id=deployment.universe_id,
        account_id=deployment.account_id,
        risk_profile_id=deployment.risk_profile_id,
    )
    if not report.valid:
        raise ValidationError(
            "запуск невозможен: " + "; ".join(report.errors),
            code="deployment_invalid",
            details={"report": report.as_dict()},
        )
    now = utc_now_iso()
    runtime = dict(deployment.runtime)
    runtime.update(
        {
            "automatic_worker": AUTOMATIC_WORKER,
            "note": RUNTIME_NOTE,
            "started_at": runtime.get("started_at") or now,
            "running_since": now,
            "paused_at": None,
            "last_error": None,
        }
    )
    with get_databases().models.transaction() as tx:
        tx.execute(
            "UPDATE deployments SET status='running', runtime=?, updated_at=?"
            " WHERE deployment_id=?",
            (json.dumps(runtime, ensure_ascii=False), now, deployment_id),
        )
    return get_deployment(deployment_id)


def pause(deployment_id: str) -> DeploymentView:
    deployment = get_deployment(deployment_id)
    assert_deployment_transition(deployment.status, "paused")
    now = utc_now_iso()
    runtime = dict(deployment.runtime)
    runtime.update(
        {
            "automatic_worker": AUTOMATIC_WORKER,
            "paused_at": now,
            "note": (
                "Пауза останавливает приём новых решений. Открытые намерения в outbox "
                "не отменяются автоматически."
            ),
        }
    )
    with get_databases().models.transaction() as tx:
        tx.execute(
            "UPDATE deployments SET status='paused', runtime=?, updated_at=?"
            " WHERE deployment_id=?",
            (json.dumps(runtime, ensure_ascii=False), now, deployment_id),
        )
    return get_deployment(deployment_id)


def stop(deployment_id: str) -> DeploymentView:
    """Terminal stop from any live state."""
    deployment = get_deployment(deployment_id)
    assert_deployment_transition(deployment.status, "stopped")
    now = utc_now_iso()
    runtime = dict(deployment.runtime)
    runtime.update(
        {
            "automatic_worker": AUTOMATIC_WORKER,
            "stopped_at": now,
            "note": (
                "Развёртывание остановлено. Позиции и намерения не меняются: "
                "закрытие позиций — отдельное решение."
            ),
        }
    )
    with get_databases().models.transaction() as tx:
        tx.execute(
            "UPDATE deployments SET status='stopped', runtime=?, updated_at=?"
            " WHERE deployment_id=?",
            (json.dumps(runtime, ensure_ascii=False), now, deployment_id),
        )
    return get_deployment(deployment_id)


def heartbeat(
    deployment_id: str, *, note: str = "", metrics: dict[str, Any] | None = None,
    actor: str = "manual",
) -> dict[str, Any]:
    """Record an expert diagnostic ping. There is no worker to answer it."""
    deployment = get_deployment(deployment_id)
    if deployment.status != "running":
        raise ConflictError(
            f"heartbeat принимается только в статусе running (текущий: {deployment.status})",
            code="not_running",
            details={"status": deployment.status},
        )
    now = utc_now_iso()
    runtime = dict(deployment.runtime)
    history = runtime.get("heartbeat_history")
    if not isinstance(history, list):
        history = []
    history.append({"at": now, "note": note.strip()[:500], "actor": actor})
    runtime["heartbeats"] = int(runtime.get("heartbeats") or 0) + 1
    runtime["heartbeat_history"] = history[-20:]
    runtime["automatic_worker"] = AUTOMATIC_WORKER
    if metrics:
        runtime["last_metrics"] = metrics
    with get_databases().models.transaction() as tx:
        tx.execute(
            "UPDATE deployments SET last_heartbeat=?, runtime=?, updated_at=?"
            " WHERE deployment_id=?",
            (now, json.dumps(runtime, ensure_ascii=False), now, deployment_id),
        )
    updated = get_deployment(deployment_id)
    return {
        "deployment_id": deployment_id,
        "status": updated.status,
        "last_heartbeat": now,
        "automatic_worker": AUTOMATIC_WORKER,
        "heartbeats": runtime["heartbeats"],
        "note": (
            "Heartbeat — экспертная диагностика. Автоматический воркер не реализован "
            "и не запускается; отметка не означает, что торговля ведётся."
        ),
        "runtime": updated.runtime,
    }


def runtime_payload(deployment_id: str) -> dict[str, Any]:
    deployment = get_deployment(deployment_id)
    runtime = dict(deployment.runtime)
    runtime["automatic_worker"] = AUTOMATIC_WORKER
    runtime.setdefault("note", RUNTIME_NOTE)
    return {
        "deployment_id": deployment_id,
        "name": deployment.name,
        "status": deployment.status,
        "automatic_worker": AUTOMATIC_WORKER,
        "last_heartbeat": deployment.last_heartbeat,
        "runtime": runtime,
        "risk_profile_id": deployment.risk_profile_id,
        "account_id": deployment.account_id,
        "model_id": deployment.model_id,
        "universe_id": deployment.universe_id,
        "updated_at": deployment.updated_at,
    }


# ---------------------------------------------------------------------------
# Decisions → outbox intents
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Decision:
    instrument_id: str
    side: str
    quantity: int
    price: Decimal | str | None = None
    order_type: str = "limit"
    client_order_id: str | None = None
    weight: Decimal | str | None = None
    confidence: Decimal | str | None = None
    reason: str = ""


@dataclass(slots=True)
class DecisionBatchResult:
    deployment_id: str
    received: int
    accepted: int
    rejected: int
    intents: list[dict[str, Any]]
    errors: list[dict[str, Any]]
    orders_placed: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "deployment_id": self.deployment_id,
            "received": self.received,
            "accepted": self.accepted,
            "rejected": self.rejected,
            "intents": self.intents,
            "errors": self.errors,
            "orders_placed": self.orders_placed,
            "automatic_worker": AUTOMATIC_WORKER,
            "note": (
                "Решения превращены в намерения outbox. Заявки брокеру не отправлялись "
                "и локальные заявки не создавались: подтверждение — отдельное действие."
            ),
        }


def submit_decisions(
    deployment_id: str, decisions: list[Decision], *, actor: str = "deployment"
) -> DecisionBatchResult:
    """Convert a decision batch into outbox intents (never into orders)."""
    deployment = get_deployment(deployment_id)
    if deployment.status != "running":
        raise ConflictError(
            f"решения принимаются только от запущенного развёртывания "
            f"(текущий статус: {deployment.status})",
            code="not_running",
            details={"status": deployment.status},
        )
    if deployment.account_id is None:
        raise ValidationError(
            "развёртывание не привязано к счёту: намерения создать некуда",
            code="deployment_without_account",
        )
    from ..research.registry import require_active_algorithm
    model=get_databases().models.query_one("SELECT algorithm FROM models WHERE model_id=?",(deployment.model_id,))
    if model:require_active_algorithm(model["algorithm"])
    if not decisions:
        raise ValidationError("батч решений пуст", code="empty_decisions")
    if len(decisions) > 200:
        raise ValidationError("батч больше 200 решений", code="decision_batch_too_large")
    account = get_row(deployment.account_id)
    if str(account["mode"]) == "live":
        raise ValidationError(
            "реальный режим закрыт до подтверждения официального API БКС",
            code="live_disabled",
        )

    intents: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for index, decision in enumerate(decisions):
        try:
            if not decision.instrument_id.strip():
                raise ValidationError("instrument_id обязателен", code="invalid_instrument_id")
            if decision.side not in {"buy", "sell"}:
                raise ValidationError("side должен быть buy или sell", code="invalid_side")
            if decision.quantity <= 0:
                raise ValidationError("количество должно быть положительным", code="invalid_quantity")
            client_order_id = (
                decision.client_order_id
                or f"dep-{deployment_id}-{index}-{utc_now_iso()}"
            ).strip()
            price_value = (
                None
                if decision.price is None
                else as_decimal(decision.price, field_name="price")
            )
            if price_value is not None and price_value <= ZERO:
                raise ValidationError("цена должна быть положительной", code="invalid_price")
            intent = create_intent(
                IntentRequest(
                    account_id=deployment.account_id,
                    client_order_id=client_order_id,
                    quantity=decision.quantity,
                    side=decision.side,
                    instrument_id=decision.instrument_id,
                    price=price_value,
                    order_type=decision.order_type,
                    deployment_id=deployment_id,
                    model_id=deployment.model_id,
                    extra={
                        "decision_reason": decision.reason,
                        "decision_weight": None
                        if decision.weight is None
                        else str(decision.weight),
                        "decision_confidence": None
                        if decision.confidence is None
                        else str(decision.confidence),
                        "expert": actor,
                    },
                )
            )
            intents.append(intent.as_dict())
        except (ValidationError, ConflictError) as exc:
            errors.append(
                {
                    "index": index,
                    "instrument_id": decision.instrument_id,
                    "code": getattr(exc, "code", "invalid"),
                    "message": getattr(exc, "message", str(exc)),
                }
            )

    now = utc_now_iso()
    runtime = dict(deployment.runtime)
    runtime["decisions_received"] = int(runtime.get("decisions_received") or 0) + len(decisions)
    runtime["intents_created"] = int(runtime.get("intents_created") or 0) + len(intents)
    runtime["automatic_worker"] = AUTOMATIC_WORKER
    with get_databases().models.transaction() as tx:
        _update_runtime(tx, deployment_id, runtime, now)
    return DecisionBatchResult(
        deployment_id=deployment_id,
        received=len(decisions),
        accepted=len(intents),
        rejected=len(errors),
        intents=intents,
        errors=errors,
    )


def decisions_history(deployment_id: str) -> dict[str, Any]:
    """Decision/intent counters kept in the deployment runtime."""
    deployment = get_deployment(deployment_id)
    runtime = deployment.runtime
    return {
        "deployment_id": deployment_id,
        "status": deployment.status,
        "decisions_received": int(runtime.get("decisions_received") or 0),
        "intents_created": int(runtime.get("intents_created") or 0),
        "automatic_worker": AUTOMATIC_WORKER,
        "note": RUNTIME_NOTE,
    }


def deployments_summary() -> dict[str, Any]:
    db = get_databases().models
    rows = db.query_all(
        "SELECT status, COUNT(*) AS total FROM deployments GROUP BY status ORDER BY status"
    )
    counts = {status: 0 for status in DEPLOYMENT_STATUSES}
    for row in rows:
        counts[str(row["status"])] = int(row["total"])
    return {
        "counts": counts,
        "total": sum(counts.values()),
        "automatic_worker": AUTOMATIC_WORKER,
        "note": RUNTIME_NOTE,
    }


__all__ = [
    "AUTOMATIC_WORKER",
    "DEPLOYMENT_STATUSES",
    "LEGAL_DEPLOYMENT_TRANSITIONS",
    "RUNTIME_NOTE",
    "CreateDeploymentRequest",
    "Decision",
    "DecisionBatchResult",
    "DeploymentView",
    "ValidationReport",
    "assert_deployment_transition",
    "create_deployment",
    "decisions_history",
    "deployments_summary",
    "get_deployment",
    "heartbeat",
    "list_deployments",
    "pause",
    "runtime_payload",
    "start",
    "stop",
    "submit_decisions",
    "validate_and_advance",
    "validate_deployment",
]
