"""System router: health, readiness, capabilities, algorithm catalog."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from .. import __version__
from ..config import get_settings
from ..db import get_databases
from ..dto import ApiModel
from ..jobs import JOB_KINDS, registered_kinds
from ..timeutil import utc_now_iso

router = APIRouter(tags=["system"])


class HealthResponse(ApiModel):
    status: str
    version: str
    time: str


class ReadyCheck(ApiModel):
    name: str
    ok: bool
    detail: str = ""


class ReadyResponse(ApiModel):
    ready: bool
    checks: list[ReadyCheck]


class CapabilitiesResponse(ApiModel):
    environment: str
    market: str
    broker: str
    live_trading: bool
    live_reason: str
    algorithms: list[str]
    available_algorithms: list[str]
    job_kinds: dict[str, bool]
    heavy_job_slots: int
    features: dict[str, bool]
    limits: dict[str, Any]


class AlgorithmEntry(ApiModel):
    algorithm_id: str
    label: str
    family: str
    status: str
    reason: str
    requires: list[str]


@router.get("/health", response_model=HealthResponse, summary="Liveness probe")
def health() -> HealthResponse:
    return HealthResponse(status="ok", version=__version__, time=utc_now_iso())


@router.get("/ready", response_model=ReadyResponse, summary="Readiness probe")
def ready() -> ReadyResponse:
    checks: list[ReadyCheck] = []
    try:
        report = get_databases().integrity_check()
        for key, value in report.items():
            checks.append(ReadyCheck(name=f"sqlite:{key}", ok=value == "ok", detail=value))
    except Exception as exc:  # noqa: BLE001 - readiness must never raise
        checks.append(ReadyCheck(name="sqlite", ok=False, detail=str(exc)))

    settings = get_settings()
    try:
        settings.cache_dir.mkdir(parents=True, exist_ok=True)
        probe = settings.cache_dir / ".write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        checks.append(ReadyCheck(name="cache_dir", ok=True, detail=str(settings.cache_dir)))
    except Exception as exc:  # noqa: BLE001
        checks.append(ReadyCheck(name="cache_dir", ok=False, detail=str(exc)))

    return ReadyResponse(ready=all(check.ok for check in checks), checks=checks)


@router.get("/api/capabilities", response_model=CapabilitiesResponse, summary="Feature flags")
def capabilities() -> CapabilitiesResponse:
    settings = get_settings()
    from ..research.registry import ALGORITHM_CATALOG, catalog_status, catalog_reason

    from ..research.rl import gpu_available

    available = [entry.algorithm_id for entry in ALGORITHM_CATALOG if catalog_status(entry) == "available"]
    return CapabilitiesResponse(
        environment=settings.environment,
        market="MOEX",
        broker="BCS",
        live_trading=False,
        live_reason=(
            "Реальный режим закрыт до проверки прав доступа, адаптера исполнения и сверки БКС"
        ),
        algorithms=[entry.algorithm_id for entry in ALGORITHM_CATALOG],
        available_algorithms=available,
        job_kinds=registered_kinds(),
        heavy_job_slots=settings.heavy_job_slots,
        features={
            "paper_trading": True,
            "replay": True,
            "screener": True,
            "feature_graph": True,
            "training": True,
            "gpu_training": gpu_available(),
            "bcs_live": False,
            "bcs_sandbox": False,
            "outbox": True,
        },
        limits={
            "job_kinds": len(JOB_KINDS),
            "page_size_max": 200,
            "price_steps_from_catalog": True,
        },
    )


@router.get("/api/algorithms", response_model=list[AlgorithmEntry], summary="Algorithm catalog")
def algorithms() -> list[AlgorithmEntry]:
    from ..research.registry import ALGORITHM_CATALOG, catalog_status, catalog_reason

    return [
        AlgorithmEntry(
            algorithm_id=entry.algorithm_id,
            label=entry.label,
            family=entry.family,
            status=catalog_status(entry),
            reason=catalog_reason(entry),
            requires=list(entry.requires),
        )
        for entry in ALGORITHM_CATALOG
    ]


@router.get("/api/plugins", response_model=list[dict[str, Any]], summary="Registered handlers")
def plugins() -> list[dict[str, Any]]:
    return [
        {
            "kind": kind.name,
            "weight": kind.weight.value,
            "description": kind.description,
            "registered": registered,
        }
        for kind, registered in (
            (meta, registered_kinds().get(meta_name, False)) for meta_name, meta in JOB_KINDS.items()
        )
    ]
