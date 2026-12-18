"""Screener router.

Paths (spec §11)::

    POST /api/screeners/runs          -> 202 job ``screener_run`` (Idempotency-Key required)
    GET  /api/screeners/runs          -> page of runs
    GET  /api/screeners/runs/{run_id} -> one run with results/excluded/summary

The run itself is a heavy job: the HTTP call only validates the request and
enqueues it, then the caller follows ``events_url``. Persisted rows live in
``screener_runs`` (see :mod:`traider.schema`).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import JSONResponse

from ..dto import ApiModel, StrictRequest
from ..errors import FieldError, NotFoundError, ValidationError
from ..ids import new_id
from ..jobs import get_job_manager
from ..routers._common import run_idempotent
from ..screener.engine import (
    DEFAULT_SCREENER_HORIZON_MIN,
    DEFAULT_SCREENER_INTERVAL_MIN,
    SCREENER_PRESETS,
    ScreenerRequest,
    list_runs,
    load_run,
    queued_run_row,
)

#: Routes without a prefix, so the versioned alias can mount the *same* handlers
#: under a second prefix without duplicating them.
base_router = APIRouter(tags=["screener"])


class ScreenerRunRequest(StrictRequest):
    """Request body for a historical screener run."""

    interval_min: int = DEFAULT_SCREENER_INTERVAL_MIN
    horizon_min: int = DEFAULT_SCREENER_HORIZON_MIN
    horizon_days: int | None = None
    positions: int = 5
    candidates: int = 20
    preset: str = "balanced"
    lookback_days: int = 30
    min_observations: int = 120
    max_gap_ratio: float = 0.35
    max_staleness_minutes: int = 60
    capital: float = 100_000.0
    instrument_ids: list[str] | None = None
    horizons: list[int] | None = None
    horizons_days: list[int] | None = None
    as_of: str | None = None
    auto_prepare: bool = True
    universe: str = "history"
    #: ``daily`` (по умолчанию) или ``intraday`` — сетка удержаний 15…360 минут.
    mode: str = "daily"
    horizons_min: list[int] | None = None
    force_session_close: bool = True
    strategies: list[str] | None = None


class ScreenerRunDto(ApiModel):
    run_id: str
    job_id: str | None = None
    status: str
    as_of: str
    preset: str
    horizon_min: int
    horizon_days: int | None = None
    interval_min: int
    positions: int
    params: dict[str, Any]
    results: list[dict[str, Any]]
    excluded: list[dict[str, Any]]
    summary: dict[str, Any]
    error: str | None = None
    created_at: str
    finished_at: str | None = None
    survivorship_bias: bool = True
    events_url: str | None = None
    #: Матрица «правило × удержание» (внутридневной режим).
    horizon_table: dict[str, Any] = {}
    mode: str = "daily"


class ScreenerRunListDto(ApiModel):
    items: list[ScreenerRunDto]
    next_cursor: str | None = None
    total: int


@base_router.post(
    "/runs",
    status_code=202,
    summary="Запустить исторический скринер",
    responses={
        202: {"description": "Задача поставлена в очередь"},
        422: {"description": "Некорректные параметры или отсутствует Idempotency-Key"},
    },
)
async def start_run(
    payload: ScreenerRunRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    # Validate before enqueueing: a bad request must fail with 422 here and now,
    # not asynchronously inside the job where the UI cannot tie it to a field.
    parsed = ScreenerRequest.parse(payload.model_dump(mode="json", exclude_none=True))
    run_id = new_id("scr")
    job_request = {
        "run_id": run_id,
        "interval_min": parsed.interval_min,
        "horizon_min": parsed.horizon_min,
        "horizon_days": parsed.horizon_days,
        "positions": parsed.positions,
        "candidates": parsed.candidates,
        "preset": parsed.preset,
        "lookback_days": parsed.lookback_days,
        "min_observations": parsed.min_observations,
        "max_gap_ratio": parsed.max_gap_ratio,
        "max_staleness_minutes": parsed.max_staleness_minutes,
        "capital": parsed.capital,
        "instrument_ids": parsed.instrument_ids,
        "horizons": list(parsed.horizons),
        "as_of": parsed.as_of_iso,
        "auto_prepare": parsed.auto_prepare,
        "universe": parsed.universe,
        "mode": parsed.mode,
        "force_session_close": parsed.force_session_close,
        "strategies": list(parsed.strategies),
        "trigger": "manual",
    }
    request_id = getattr(request.state, "request_id", "")

    async def _enqueue() -> tuple[int, dict[str, Any]]:
        # Pre-insert the ``queued`` row so the UI can poll the run endpoint
        # immediately after the 202, before the heavy slot picks the job up.
        queued_run_row(run_id=run_id, job_id="", request=parsed)
        job = get_job_manager().submit(
            "screener_run",
            job_request,
            priority=40,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )
        from ..db import get_databases

        get_databases().models.execute(
            "UPDATE screener_runs SET job_id=? WHERE run_id=?", (job["job_id"], run_id)
        )
        body = {
            "run_id": run_id,
            "job_id": job["job_id"],
            "status": job["status"],
            "as_of": parsed.as_of_iso,
            "events_url": job["events_url"],
            "note": (
                "Скринер выполняется в фоне. Результат появится в GET /api/screeners/runs/"
                f"{run_id} после завершения задачи."
            ),
        }
        return 202, body

    return await run_idempotent(
        scope="screener:run",
        key=idempotency_key,
        payload=job_request,
        handler=_enqueue,
        what="screener run",
    )


@base_router.get("/runs", response_model=ScreenerRunListDto, summary="История запусков скринера")
def runs_index(
    limit: int = Query(default=50, ge=1, le=200, description="Размер страницы"),
    cursor: str | None = Query(default=None, description="Курсор следующей страницы"),
) -> ScreenerRunListDto:
    offset = _offset(cursor)
    rows, total = list_runs(limit=limit, offset=offset)
    items = [_dto(row) for row in rows]
    next_cursor = str(offset + limit) if offset + limit < total else None
    return ScreenerRunListDto(items=items, next_cursor=next_cursor, total=total)


@base_router.get(
    "/runs/{run_id}",
    response_model=ScreenerRunDto,
    summary="Детали запуска скринера",
    responses={404: {"description": "Запуск не найден"}},
)
def run_detail(run_id: str) -> ScreenerRunDto:
    row = load_run(run_id=run_id)
    if row is None:
        raise NotFoundError(
            f"запуск скринера {run_id} не найден",
            code="screener_run_not_found",
            details={"run_id": run_id},
        )
    return _dto(row)


@base_router.get("/presets", response_model=dict[str, str], summary="Пресеты скринера")
def presets() -> dict[str, str]:
    labels = {
        "balanced": "Сбалансированный",
        "volatile": "Высокая волатильность",
        "liquid": "Ликвидные",
    }
    return {name: labels.get(name, name) for name in SCREENER_PRESETS}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _dto(row: dict[str, Any]) -> ScreenerRunDto:
    events_url = (
        f"/api/v1/jobs/{row['job_id']}/events" if row.get("job_id") else None
    )
    params = row.get("params") or {}
    horizon_min = int(row["horizon_min"])
    raw_days = params.get("horizon_days")
    horizon_days = (
        int(raw_days)
        if raw_days is not None
        else (horizon_min // 520 if horizon_min % 520 == 0 and horizon_min > 0 else None)
    )
    return ScreenerRunDto(
        run_id=str(row["run_id"]),
        job_id=row.get("job_id"),
        status=str(row["status"]),
        as_of=str(row["as_of"]),
        preset=str(row["preset"]),
        horizon_min=horizon_min,
        horizon_days=horizon_days,
        interval_min=int(row["interval_min"]),
        positions=int(row["positions"]),
        params=params,
        results=row.get("results") or [],
        excluded=row.get("excluded") or [],
        summary=row.get("summary") or {},
        error=row.get("error"),
        created_at=str(row["created_at"]),
        finished_at=row.get("finished_at"),
        survivorship_bias=bool(row.get("survivorship_bias", True)),
        events_url=events_url,
        horizon_table=row.get("horizon_table") or {},
        mode=str(params.get("mode") or "daily"),
    )


def _offset(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        value = int(cursor)
    except ValueError as exc:
        raise ValidationError(
            "invalid cursor",
            code="invalid_cursor",
            field_errors=[_fe("cursor", "некорректный курсор")],
        ) from exc
    if value < 0:
        raise ValidationError(
            "invalid cursor",
            code="invalid_cursor",
            field_errors=[_fe("cursor", "некорректный курсор")],
        )
    return value


#: Legacy-compatible surface required by the spec matrix.
router = APIRouter(prefix="/api/screeners", tags=["screener"])
router.include_router(base_router)

def _fe(field: str, message: str, code: str = "invalid") -> FieldError:
    """Build one ``FieldError`` (keeps validation blocks readable)."""
    return FieldError(field=field, message=message, code=code)


__all__ = ["base_router", "router"]
