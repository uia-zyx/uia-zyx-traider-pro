"""Jobs router: submit, list, snapshot, SSE, cancel, resume.

Contract highlights (spec §11)::

    POST /api/v1/jobs                 -> 202 {job_id, events_url, status}
    GET  /api/v1/jobs                 -> page of jobs
    GET  /api/v1/jobs/active          -> queued + running
    GET  /api/v1/jobs/{id}            -> single job
    GET  /api/v1/jobs/{id}/events     -> SSE with Last-Event-ID replay
    GET  /api/v1/jobs/{id}/snapshot   -> full state after a disconnect
    POST /api/v1/jobs/{id}/cancel     -> request cancellation
    POST /api/v1/jobs/{id}/resume     -> real repeat (not a checkpoint restore)
    GET  /api/v1/jobs/{id}/logs       -> tail of the job log
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse

from ..dto import ApiModel, StrictRequest
from ..errors import NotImplementedFeatureError, ValidationError
from ..jobs import JOB_KINDS, get_job_manager, kind_of
from ..routers._common import request_id_of, run_idempotent
from ..timeutil import utc_now_iso

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])


class JobSubmitRequest(StrictRequest):
    kind: str
    request: dict[str, Any] = {}
    priority: int = 100


class JobScope(StrictRequest):
    """Explicit payload for kinds that need a typed body (kept for OpenAPI)."""

    dataset: str | None = None
    algorithm: str | None = None


class JobEventDto(ApiModel):
    seq: int
    id: str
    event: str
    data: dict[str, Any]
    created_at: str


class JobDto(ApiModel):
    """Public job state.

    The manager serialises the whole ``jobs`` row (so the SSE snapshot and the
    polling endpoint agree). The trailing fields are internal bookkeeping — they
    are declared explicitly as optional instead of being dropped or leaked, and
    the JSON shape stays stable for the SPA.
    """

    job_id: str
    kind: str
    status: str
    weight: str
    priority: int
    progress: float
    stage: str
    message: str
    request: dict[str, Any]
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    heartbeat_at: str | None = None
    events_url: str
    terminal: bool
    attempts: int
    idempotency_key: str | None = None
    resume_of: str | None = None
    cancelled: bool = False
    owner_pid: int | None = None
    request_id: str = ""
    schema_version: int = 1


class JobListDto(ApiModel):
    items: list[JobDto]
    next_cursor: str | None = None
    total: int


@router.post(
    "",
    status_code=202,
    response_model=JobDto,
    summary="Поставить задачу в очередь",
    responses={202: {"description": "Задача принята"}},
)
async def submit_job(
    payload: JobSubmitRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    meta = kind_of(payload.kind)
    from ..jobs import UNAVAILABLE_KINDS

    if payload.kind in UNAVAILABLE_KINDS:
        raise NotImplementedFeatureError(
            UNAVAILABLE_KINDS[payload.kind], code="kind_unavailable"
        )

    manager = get_job_manager()

    def _submit() -> tuple[int, dict[str, Any]]:
        job_request = payload.request
        if job_request.get("auto_training") is True and payload.kind in {"rl_train", "train_experiment"}:
            from .research import PreflightRequest, PORTFOLIO_ALGORITHMS, resolve_automatic, preflight
            from pydantic import ValidationError as SchemaError
            try:
                automatic = PreflightRequest.model_validate(job_request)
            except SchemaError as exc:
                raise ValidationError("Некорректная конфигурация обучения", code="invalid_training") from exc
            resolved, job_request = resolve_automatic(automatic)
            expected_kind = "rl_train" if job_request["algorithm"] in PORTFOLIO_ALGORITHMS else "train_experiment"
            if expected_kind != payload.kind:
                raise ValidationError("Тип задачи не соответствует модели", code="algorithm_kind_mismatch")
            verdict = json.loads(preflight(resolved).body)
            if not verdict["ready"]:
                raise ValidationError("Проверка обучения не пройдена", code="training_not_ready",
                                      details={"errors": verdict["errors"]})
        created = manager.submit(
            payload.kind,
            job_request,
            priority=payload.priority,
            idempotency_key=idempotency_key,
            request_id=request_id_of(request),
        )
        return 202, created

    if idempotency_key:
        body = await run_idempotent(
            scope=f"jobs:{payload.kind}",
            key=idempotency_key,
            payload=payload.model_dump(mode="json"),
            handler=lambda: _sync(_submit),
            what="job submission",
        )
        return body

    _, created = _submit()
    return JSONResponse(status_code=202, content=created)


async def _sync(fn: Any) -> tuple[int, dict[str, Any]]:
    return fn()


@router.get("", response_model=JobListDto, summary="Список задач")
def list_jobs(
    status: str | None = Query(default=None),
    kind: str | None = Query(default=None),
    kinds: str | None = Query(
        default=None,
        description="Несколько видов задач через запятую: единая сортировка и курсор",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None),
) -> JobListDto:
    """List jobs with a stable cursor.

    ``kinds`` exists so a merged view (supervised + portfolio experiments) is one
    query with **one** ordering and **one** cursor. Fetching two kinds separately
    and concatenating them produced a mixed cursor that skipped or repeated rows.
    """
    offset = int(cursor) if cursor else 0
    kind_filter: list[str] | None = None
    if kinds:
        kind_filter = [item.strip() for item in kinds.split(",") if item.strip()] or None
    items, total = get_job_manager().list(
        status=status, kind=kind, kinds=kind_filter, limit=limit, offset=offset
    )
    next_cursor = str(offset + limit) if offset + limit < total else None
    return JobListDto(items=[JobDto(**item) for item in items], next_cursor=next_cursor, total=total)


@router.get("/active", response_model=list[JobDto], summary="Активные задачи")
def active_jobs() -> list[JobDto]:
    return [JobDto(**item) for item in get_job_manager().active()]


@router.get("/kinds", response_model=dict[str, str], summary="Доступные виды задач")
def job_kinds() -> dict[str, str]:
    from ..jobs import registered_kinds

    registered = registered_kinds()
    return {name: meta.description for name, meta in JOB_KINDS.items() if registered.get(name)}


@router.get("/{job_id}", response_model=JobDto, summary="Состояние задачи")
def get_job(job_id: str) -> JobDto:
    return JobDto(**get_job_manager().get(job_id))


@router.get("/{job_id}/snapshot", summary="Полное состояние после разрыва SSE")
def job_snapshot(job_id: str) -> dict[str, Any]:
    return get_job_manager().snapshot(job_id)


@router.get("/{job_id}/training-trace", summary="Скачать журнал обучения")
def training_trace(job_id: str) -> FileResponse:
    from ..research.audit import path_for
    from ..errors import NotFoundError

    state = get_job_manager().get(job_id)
    path = path_for(job_id)
    if not state["terminal"] or not path.is_file():
        raise NotFoundError("Журнал обучения ещё не доступен", code="no_training_trace")
    return FileResponse(path,media_type="application/x-ndjson",filename=path.name,headers={"Cache-Control":"no-store"})


@router.get("/{job_id}/logs", summary="Хвост журнала задачи")
def job_logs(job_id: str, limit: int = Query(default=200, ge=1, le=1000)) -> dict[str, Any]:
    manager = get_job_manager()
    manager.get(job_id)  # 404 when unknown
    from ..research.audit import path_for
    return {"job_id": job_id, "has_training_trace": path_for(job_id).is_file(), "logs": manager.log_tail(job_id, limit=limit)}


@router.get(
    "/{job_id}/events",
    summary="SSE прогресс задачи",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def job_events(
    job_id: str,
    request: Request,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    cursor: int | None = Query(default=None, alias="last_event_id"),
) -> StreamingResponse:
    manager = get_job_manager()
    manager.get(job_id)  # raise 404 before opening the stream

    resume_from = 0
    if last_event_id:
        try:
            resume_from = int(last_event_id)
        except ValueError:
            resume_from = 0
    elif cursor is not None:
        resume_from = max(0, cursor)

    async def _stream():
        # Replay is synchronous SQLite; run in a thread to keep the loop free.
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        def _pump() -> None:
            try:
                for event in manager.iter_events(job_id, last_event_id=resume_from):
                    loop.call_soon_threadsafe(queue.put_nowait, event)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        loop.run_in_executor(None, _pump)
        while True:
            if await request.is_disconnected():
                return
            try:
                item = await asyncio.wait_for(queue.get(), timeout=1.0)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if item is None:
                return
            payload = json.dumps(item["data"], ensure_ascii=False, default=str)
            yield f"id: {item['id']}\nevent: {item['event']}\ndata: {payload}\n\n"

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{job_id}/cancel", response_model=JobDto, summary="Отменить задачу")
def cancel_job(job_id: str) -> JobDto:
    return JobDto(**get_job_manager().cancel(job_id))


class ResumeResponse(ApiModel):
    job: JobDto
    resumed_from: str
    note: str


@router.post(
    "/{job_id}/resume",
    response_model=ResumeResponse,
    summary="Повторить задачу (полный перезапуск, не восстановление checkpoint)",
)
def resume_job(job_id: str, request: Request) -> ResumeResponse:
    created = get_job_manager().resume(job_id, request_id=request_id_of(request))
    return ResumeResponse(
        job=JobDto(**created),
        resumed_from=job_id,
        note=(
            "Это повторный запуск с теми же параметрами. Восстановление из checkpoint "
            "не выполнялось; если trainer сохранил warm restart, он помечен в результате."
        ),
    )


@router.delete("/{job_id}", status_code=204, summary="Удалить завершённую задачу")
def delete_job(job_id: str) -> Response:
    manager = get_job_manager()
    state = manager.get(job_id)
    if not state["terminal"]:
        raise ValidationError(
            "нельзя удалить активную задачу: сначала отмените её",
            code="job_active",
        )
    from ..db import get_databases

    db = get_databases().jobs
    with db.transaction() as tx:
        tx.execute("DELETE FROM jobs WHERE job_id=?", (job_id,))
    from ..research.audit import path_for
    path_for(job_id).unlink(missing_ok=True)
    return Response(status_code=204, headers={"X-Deleted-At": utc_now_iso()})
