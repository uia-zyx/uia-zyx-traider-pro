"""Cache inspection and maintenance endpoints.

Garbage collection always previews first: the UI shows what *will* be removed
and what is protected by a pin or an active lease. A bare ``POST`` never
silently deletes artifacts a running training job may still need. The product
is a local single-user service without authentication, so no admin token is
required (the preview + protected-set rules are the safety mechanism).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from ..cache import LEVELS, get_artifact_cache
from ..dto import ApiModel
from ..errors import ValidationError
from ..timeutil import utc_now
from ._common import parse_json_field

router = APIRouter(tags=["cache"])


class CacheStatsResponse(ApiModel):
    generated_at: str
    levels: list[str]
    total_artifacts: int
    total_bytes: int
    hit_rate: float
    hits: int
    misses: int
    pins: int
    build_seconds: float
    by_level: dict[str, int]


class CacheVerifyResponse(ApiModel):
    checked: int
    corrupt: list[dict[str, Any]]
    missing: list[dict[str, Any]]
    ok: bool


class GcEntry(ApiModel):
    artifact_id: str
    kind: str
    size_bytes: int
    created_at: str
    reasons: list[str] = []


class GcPreviewResponse(ApiModel):
    removable: list[GcEntry]
    protected: list[GcEntry]
    reclaimable_bytes: int
    count: int


class GcResponse(ApiModel):
    removed: int
    requested: int
    protected: int


@router.get("/api/v1/cache/stats", response_model=CacheStatsResponse)
@router.get("/api/cache/stats", response_model=CacheStatsResponse, include_in_schema=False)
def cache_stats(limit: int = Query(default=500, ge=1, le=5000)) -> CacheStatsResponse:
    cache = get_artifact_cache()
    raw = cache.stats_dict(limit=limit)

    # ``stats_dict`` returns the raw aggregate keyed by level plus a per-process
    # session block; normalise it into the documented shape without inventing
    # numbers that were never measured.
    by_level: dict[str, int] = {
        level: int(payload.get("count", 0)) for level, payload in raw["by_level"].items()
    }
    session = raw["session"]
    hits = int(session.get("hits", 0))
    misses = int(session.get("misses", 0))
    denominator = hits + misses
    return CacheStatsResponse(
        generated_at=utc_now().isoformat().replace("+00:00", "Z"),
        levels=list(LEVELS),
        total_artifacts=sum(by_level.values()),
        total_bytes=int(raw["total_bytes"]),
        hit_rate=round(hits / denominator, 4) if denominator else 0.0,
        hits=hits,
        misses=misses,
        pins=sum(int(payload.get("pins", 0)) for payload in raw["by_level"].values()),
        build_seconds=float(session.get("build_seconds", 0.0)),
        by_level=by_level,
    )


@router.get("/api/v1/cache/verify", response_model=CacheVerifyResponse)
@router.get("/api/cache/verify", response_model=CacheVerifyResponse, include_in_schema=False)
def cache_verify() -> CacheVerifyResponse:
    result = get_artifact_cache().verify()
    return CacheVerifyResponse(**result)


@router.get("/api/v1/cache/gc/preview", response_model=GcPreviewResponse)
def gc_preview(keep_last: int = Query(default=0, ge=0, le=100_000)) -> GcPreviewResponse:
    return GcPreviewResponse(**get_artifact_cache().gc_preview(keep_last=keep_last))


@router.post("/api/v1/cache/gc", response_model=GcResponse)
@router.post("/api/cache/gc", response_model=GcResponse, include_in_schema=False)
def gc(
    artifact_ids: str | None = Query(default=None, description="JSON-массив id; пусто = все удаляемые"),
) -> GcResponse:
    parsed: Any = parse_json_field(artifact_ids, None)
    if parsed is not None and not isinstance(parsed, list):
        raise ValidationError(
            "artifact_ids must be a JSON array of strings",
            code="invalid_artifact_ids",
            field_errors=[{"field": "artifact_ids", "message": "expected JSON array", "code": "invalid"}],
        )
    result = get_artifact_cache().gc(artifact_ids=parsed)
    return GcResponse(**result)
