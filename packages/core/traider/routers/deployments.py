"""Deployments lifecycle + BCS connections (both gated, both honest).

This router owns two surfaces from the normative matrix: the deployment
lifecycle (validate → create → start/pause/stop → runtime/heartbeat/decisions)
and the BCS connection records. Nothing here starts a worker or connects to a
broker:

* ``runtime`` always reports ``automatic_worker: false``;
* decisions become **outbox intents**, never orders;
* creating a BCS connection yields ``status='unconfigured'``, and any attempt to
  connect returns ``503 provider_unavailable`` with a Russian explanation.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from ..dto import ApiModel, Money, StrictRequest, paginate_params
from ..oms import bcs as bcs_svc
from ..oms import deployments as dep_svc

router = APIRouter(tags=["deployments"])


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


class DeploymentDto(ApiModel):
    deployment_id: str
    name: str
    model_id: str
    account_id: str | None = None
    universe_id: str | None = None
    status: str
    config: dict[str, Any]
    risk_profile_id: str | None = None
    last_heartbeat: str | None = None
    runtime: dict[str, Any]
    created_at: str
    updated_at: str


class DeploymentListDto(ApiModel):
    items: list[DeploymentDto]
    next_cursor: str | None = None
    total: int
    automatic_worker: bool
    note: str


class ValidateRequest(StrictRequest):
    model_id: str
    universe_id: str | None = None
    account_id: str | None = None
    risk_profile_id: str | None = None


class DeploymentCreateRequest(StrictRequest):
    name: str
    model_id: str
    account_id: str | None = None
    universe_id: str | None = None
    risk_profile_id: str | None = None
    config: dict[str, Any] = {}


class ValidateResponse(ApiModel):
    valid: bool
    errors: list[str]
    warnings: list[str]
    checks: list[dict[str, Any]]
    model: dict[str, Any] | None = None
    universe: dict[str, Any] | None = None
    account: dict[str, Any] | None = None
    risk_profile: dict[str, Any] | None = None
    note: str


class HeartbeatRequest(StrictRequest):
    note: str = ""
    metrics: dict[str, Any] | None = None


class DecisionItem(StrictRequest):
    instrument_id: str
    side: str
    quantity: int
    price: Money | None = None
    order_type: str = "limit"
    client_order_id: str | None = None
    weight: Money | None = None
    confidence: Money | None = None
    reason: str = ""


class DecisionsRequest(StrictRequest):
    decisions: list[DecisionItem]


class DecisionsResponse(ApiModel):
    deployment_id: str
    received: int
    accepted: int
    rejected: int
    intents: list[dict[str, Any]]
    errors: list[dict[str, Any]]
    orders_placed: int
    automatic_worker: bool
    note: str


class BcsConnectionRequest(StrictRequest):
    label: str
    endpoint: str = ""
    credentials_ref: str = ""
    note: str = ""


class BcsConnectionDto(ApiModel):
    connection_id: str
    label: str
    status: str
    endpoint: str
    credentials_ref: str
    live_confirmed: bool
    capabilities: dict[str, Any]
    created_at: str
    updated_at: str
    live_available: bool
    provider: str
    reason: str


class BcsConnectionListDto(ApiModel):
    items: list[BcsConnectionDto]
    next_cursor: str | None = None
    total: int
    live_available: bool
    reason: str


def _deployment_dto(view: dep_svc.DeploymentView) -> DeploymentDto:
    return DeploymentDto(
        deployment_id=view.deployment_id,
        name=view.name,
        model_id=view.model_id,
        account_id=view.account_id,
        universe_id=view.universe_id,
        status=view.status,
        config=view.config,
        risk_profile_id=view.risk_profile_id,
        last_heartbeat=view.last_heartbeat,
        runtime=view.runtime,
        created_at=view.created_at,
        updated_at=view.updated_at,
    )


def _bcs_dto(view: bcs_svc.ConnectionView) -> BcsConnectionDto:
    payload = view.as_dict()
    return BcsConnectionDto(**payload)


# ---------------------------------------------------------------------------
# Deployments
# ---------------------------------------------------------------------------


@router.post(
    "/api/v1/deployments/validate",
    response_model=ValidateResponse,
    summary="Проверить развёртывание (модель, вселенная, счёт, профиль)",
)
def validate_deployment(payload: ValidateRequest) -> ValidateResponse:
    report = dep_svc.validate_deployment(
        model_id=payload.model_id,
        universe_id=payload.universe_id,
        account_id=payload.account_id,
        risk_profile_id=payload.risk_profile_id,
    )
    return ValidateResponse(**report.as_dict())


@router.post(
    "/api/v1/deployments",
    status_code=201,
    response_model=DeploymentDto,
    summary="Создать развёртывание (draft; автоматически не запускается)",
)
def create_deployment(payload: DeploymentCreateRequest) -> DeploymentDto:
    view = dep_svc.create_deployment(
        dep_svc.CreateDeploymentRequest(
            name=payload.name,
            model_id=payload.model_id,
            account_id=payload.account_id,
            universe_id=payload.universe_id,
            risk_profile_id=payload.risk_profile_id,
            config=payload.config,
        )
    )
    return _deployment_dto(view)


@router.get(
    "/api/v1/deployments",
    response_model=DeploymentListDto,
    summary="Список развёртываний",
)
def list_deployments(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> DeploymentListDto:
    offset, limit_value = paginate_params(limit, cursor)
    items, total = dep_svc.list_deployments(status=status, limit=limit_value, offset=offset)
    next_token = str(offset + limit_value) if offset + limit_value < total else None
    return DeploymentListDto(
        items=[_deployment_dto(item) for item in items],
        next_cursor=next_token,
        total=total,
        automatic_worker=False,
        note=dep_svc.RUNTIME_NOTE,
    )


@router.post(
    "/api/v1/deployments/{deployment_id}/validate",
    response_model=DeploymentDto,
    summary="Проверить и перевести draft → validated",
)
def validate_existing(deployment_id: str) -> DeploymentDto:
    return _deployment_dto(dep_svc.validate_and_advance(deployment_id))


@router.post(
    "/api/v1/deployments/{deployment_id}/start",
    response_model=DeploymentDto,
    summary="Запустить (validated → running; без воркера)",
)
def start_deployment(deployment_id: str) -> DeploymentDto:
    return _deployment_dto(dep_svc.start(deployment_id))


@router.post(
    "/api/v1/deployments/{deployment_id}/pause",
    response_model=DeploymentDto,
    summary="Пауза (running → paused)",
)
def pause_deployment(deployment_id: str) -> DeploymentDto:
    return _deployment_dto(dep_svc.pause(deployment_id))


@router.post(
    "/api/v1/deployments/{deployment_id}/stop",
    response_model=DeploymentDto,
    summary="Остановить (терминальный статус)",
)
def stop_deployment(deployment_id: str) -> DeploymentDto:
    return _deployment_dto(dep_svc.stop(deployment_id))


@router.get(
    "/api/v1/deployments/{deployment_id}/runtime",
    response_model=dict[str, Any],
    summary="Состояние развёртывания (automatic_worker: false)",
)
def deployment_runtime(deployment_id: str) -> dict[str, Any]:
    return dep_svc.runtime_payload(deployment_id)


@router.post(
    "/api/v1/deployments/{deployment_id}/heartbeat",
    response_model=dict[str, Any],
    summary="Heartbeat — экспертная диагностика, не запускает воркер",
)
def deployment_heartbeat(deployment_id: str, payload: HeartbeatRequest) -> dict[str, Any]:
    return dep_svc.heartbeat(
        deployment_id,
        note=payload.note,
        metrics=payload.metrics,
        actor="manual-expert",
    )


@router.post(
    "/api/v1/deployments/{deployment_id}/decisions",
    response_model=DecisionsResponse,
    summary="Принять батч решений → намерения outbox (не заявки)",
)
def deployment_decisions(deployment_id: str, payload: DecisionsRequest) -> DecisionsResponse:
    result = dep_svc.submit_decisions(
        deployment_id,
        [
            dep_svc.Decision(
                instrument_id=item.instrument_id,
                side=item.side,
                quantity=item.quantity,
                price=item.price,
                order_type=item.order_type,
                client_order_id=item.client_order_id,
                weight=item.weight,
                confidence=item.confidence,
                reason=item.reason,
            )
            for item in payload.decisions
        ],
        actor="deployment",
    )
    return DecisionsResponse(**result.as_dict())


@router.get(
    "/api/v1/deployments/{deployment_id}/decisions",
    response_model=dict[str, Any],
    summary="Счётчики решений и намерений развёртывания",
)
def deployment_decisions_history(deployment_id: str) -> dict[str, Any]:
    return dep_svc.decisions_history(deployment_id)


# ---------------------------------------------------------------------------
# BCS connections (gated)
# ---------------------------------------------------------------------------


@router.post(
    "/api/v1/bcs/connections",
    status_code=201,
    response_model=BcsConnectionDto,
    summary="Создать запись подключения БКС (статус unconfigured)",
)
def create_bcs_connection(payload: BcsConnectionRequest) -> BcsConnectionDto:
    view = bcs_svc.create_connection(
        label=payload.label,
        endpoint=payload.endpoint,
        credentials_ref=payload.credentials_ref,
        note=payload.note,
        actor="manual",
    )
    return _bcs_dto(view)


@router.get(
    "/api/v1/bcs/connections",
    response_model=BcsConnectionListDto,
    summary="Список подключений БКС (реальный режим недоступен)",
)
def list_bcs_connections(
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> BcsConnectionListDto:
    offset, limit_value = paginate_params(limit, cursor)
    items, total = bcs_svc.list_connections(limit=limit_value, offset=offset)
    next_token = str(offset + limit_value) if offset + limit_value < total else None
    return BcsConnectionListDto(
        items=[_bcs_dto(item) for item in items],
        next_cursor=next_token,
        total=total,
        live_available=False,
        reason=bcs_svc.PROVIDER_UNAVAILABLE_MESSAGE,
    )


@router.post(
    "/api/v1/bcs/connections/{connection_id}/disable",
    response_model=BcsConnectionDto,
    summary="Отключить запись подключения БКС",
)
def disable_bcs_connection(connection_id: str) -> BcsConnectionDto:
    return _bcs_dto(bcs_svc.disable_connection(connection_id, actor="manual"))


@router.post(
    "/api/v1/bcs/connections/{connection_id}/connect",
    status_code=503,
    summary="Попытка подключения — всегда 503 provider_unavailable",
)
def connect_bcs(connection_id: str) -> None:
    """Always raises 503: there is no confirmed official BCS API."""
    bcs_svc.connect(connection_id)


@router.get(
    "/api/v1/bcs/capabilities",
    response_model=dict[str, Any],
    summary="Возможности провайдера БКС (честный отчёт)",
)
def bcs_capabilities() -> dict[str, Any]:
    return bcs_svc.capabilities()


__all__ = ["router"]
