"""Arena and replay router.

Paths::

    POST /api/arena/sessions                       -> open a paper-arena session
    GET  /api/arena/sessions                       -> page of sessions
    GET  /api/arena/sessions/{session_id}/results  -> results, only when SUCCEEDED
    POST /api/v1/replay/sessions                   -> open a replay session
    POST /api/v1/replay/{session_id}/control       -> play/pause/step/speed/reset/stop

Arena sessions run a model over a historical window and compare it to the
benchmarks; results are readable **only after** the session reaches
``succeeded`` — a partially evaluated arena is not a result, and returning
half-filled metrics would invite misreading them.

Replay sessions enforce one rule absolutely: only bars whose ``available_at`` is
at or before the virtual clock are ever returned.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from ..db import get_databases
from ..dto import ApiModel, StrictRequest
from ..errors import ConflictError, FieldError, NotFoundError, TraiderError, ValidationError
from ..ids import session_id as new_session_id
from ..research import replay as R
from ..research.trainer import load_dataset_frame, manifest_facts
from ..timeutil import from_iso, to_iso, utc_now, utc_now_iso

router = APIRouter(tags=["arena"])

#: Arena session states. ``succeeded`` is the only one that exposes results.
ARENA_STATES = ("created", "running", "succeeded", "failed", "cancelled")


class ArenaCreateRequest(StrictRequest):
    model_id: str
    dataset: str
    start: str
    end: str
    capital: str = "1000000"
    commission_bps: float = 5.0
    slippage_bps: float = 2.0
    top_k: int = 5
    note: str = ""


class ArenaMetricsDto(ApiModel):
    net_pnl: str
    net_pnl_pct: float
    max_drawdown: float
    turnover: float
    trade_count: int
    fill_rate: float


class ArenaSessionDto(ApiModel):
    session_id: str
    model_id: str
    dataset: str
    status: str
    start: str
    end: str
    capital: str
    note: str = ""
    created_at: str
    updated_at: str
    results_available: bool = False
    error: str | None = None


class ArenaSessionListDto(ApiModel):
    items: list[ArenaSessionDto]
    next_cursor: str | None = None
    total: int


class ArenaResultsDto(ApiModel):
    session_id: str
    status: str
    metrics: ArenaMetricsDto
    equity: list[dict[str, Any]]
    benchmarks: dict[str, Any]
    warnings: list[str]
    generated_at: str


class ReplayCreateRequest(StrictRequest):
    dataset: str
    start: str
    end: str
    model_id: str = ""
    account_id: str = ""
    interval_min: int = 5
    speed: float = 1.0
    instrument_ids: list[str] = []


class ReplayControlRequest(StrictRequest):
    action: str
    speed: float | None = None


class ReplaySessionDto(ApiModel):
    session_id: str
    model_id: str
    manifest_id: str
    status: str
    playing: bool
    clock: str
    start: str
    end: str
    interval_min: int
    speed: float
    account_id: str
    instrument_ids: list[str]
    bars_visible: int
    created_at: str
    updated_at: str
    detail: dict[str, Any] = {}


class ReplayControlDto(ApiModel):
    session: ReplaySessionDto
    bars: dict[str, Any]
    rule: str


# ---------------------------------------------------------------------------
# Arena
# ---------------------------------------------------------------------------


def _arena_dto(row: Any) -> ArenaSessionDto:
    data = dict(row)
    status = str(data.get("status") or "created")
    return ArenaSessionDto(
        session_id=str(data["session_id"]),
        model_id=str(data.get("model_id") or ""),
        dataset=str(data.get("manifest_id") or ""),
        status=status,
        start=str(data.get("start_at") or ""),
        end=str(data.get("end_at") or ""),
        capital=str(data.get("capital") or "0"),
        note=str(data.get("note") or ""),
        created_at=str(data["created_at"]),
        updated_at=str(data["updated_at"]),
        results_available=status == "succeeded",
        error=data.get("error"),
    )


@router.post(
    "/api/arena/sessions",
    status_code=201,
    response_model=ArenaSessionDto,
    summary="Открыть сессию арены",
    responses={
        404: {"description": "Модель или набор данных не найден"},
        422: {"description": "Некорректное окно сессии"},
    },
)
def create_arena_session(payload: ArenaCreateRequest) -> JSONResponse:
    """Create an arena session row.

    The session is *created*, not executed: a worker (or the trainer) fills the
    results. Marking it ``succeeded`` without metrics is impossible, so the UI
    can trust ``results_available``.
    """
    start_at = _parse_bound(payload.start, "start")
    end_at = _parse_bound(payload.end, "end")
    if end_at <= start_at:
        raise ValidationError(
            "окончание сессии должно быть позже начала",
            code="invalid_arena_window",
            field_errors=[FieldError(field="end", message="must be after start", code="invalid")],
        )
    models_db = get_databases().models
    model_row = models_db.query_one(
        "SELECT model_id, status FROM models WHERE model_id=?", (payload.model_id,)
    )
    if model_row is None:
        raise NotFoundError(
            f"модель {payload.model_id} не найдена",
            code="model_not_found",
            details={"model_id": payload.model_id},
        )
    facts = manifest_facts(payload.dataset)
    if int(facts.get("instrument_count") or 0) <= 0:
        raise NotFoundError(
            f"набор данных {payload.dataset} пуст или не найден",
            code="dataset_not_found",
            details={"manifest_id": payload.dataset},
        )
    session_id = new_session_id()
    now = utc_now_iso()
    with models_db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO replay_sessions(session_id, model_id, manifest_id, status, clock, start_at,
                                        end_at, speed, playing, account_id, results, created_at,
                                        updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                session_id,
                payload.model_id,
                payload.dataset,
                "created",
                to_iso(start_at),
                to_iso(start_at),
                to_iso(end_at),
                1.0,
                0,
                None,
                json.dumps(
                    {
                        "kind": "arena",
                        "capital": str(payload.capital),
                        "commission_bps": float(payload.commission_bps),
                        "slippage_bps": float(payload.slippage_bps),
                        "top_k": int(payload.top_k),
                        "note": payload.note,
                        "interval_min": 5,
                        "instrument_ids": [],
                        "bars_visible": 0,
                    },
                    ensure_ascii=False,
                ),
                now,
                now,
            ),
        )
    dto = ArenaSessionDto(
        session_id=session_id,
        model_id=payload.model_id,
        dataset=payload.dataset,
        status="created",
        start=to_iso(start_at),
        end=to_iso(end_at),
        capital=str(payload.capital),
        note=payload.note,
        created_at=now,
        updated_at=now,
        results_available=False,
    )
    return JSONResponse(status_code=201, content=dto.model_dump(mode="json"))


@router.get(
    "/api/arena/sessions",
    response_model=ArenaSessionListDto,
    summary="Сессии арены",
)
def list_arena_sessions(
    status: str | None = Query(default=None, description="Фильтр по статусу"),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None, description="Курсор следующей страницы"),
) -> ArenaSessionListDto:
    offset = _offset(cursor)
    db = get_databases().models
    clauses = ["json_extract(results, '$.kind') = 'arena'"]
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = " WHERE " + " AND ".join(clauses)
    total = int(db.scalar(f"SELECT COUNT(*) FROM replay_sessions{where}", tuple(params)) or 0)
    rows = db.query_all(
        f"SELECT * FROM replay_sessions{where} ORDER BY created_at DESC, session_id DESC"
        " LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    items: list[ArenaSessionDto] = []
    for row in rows:
        data = dict(row)
        results = _json_dict(data.get("results"))
        data.setdefault("capital", results.get("capital", "0"))
        data.setdefault("note", results.get("note", ""))
        data.setdefault("start_at", data.get("start_at"))
        items.append(_arena_dto(data))
    next_cursor = str(offset + limit) if offset + limit < total else None
    return ArenaSessionListDto(items=items, next_cursor=next_cursor, total=total)


@router.get(
    "/api/arena/sessions/{session_id}",
    response_model=ArenaSessionDto,
    summary="Одна сессия арены",
    responses={404: {"description": "Сессия не найдена"}},
)
def arena_session(session_id: str) -> ArenaSessionDto:
    """Single arena session by id (the list endpoint only pages them)."""
    row = get_databases().models.query_one(
        "SELECT * FROM replay_sessions WHERE session_id=?", (session_id,)
    )
    if row is None:
        raise NotFoundError(
            f"сессия арены {session_id} не найдена",
            code="arena_session_not_found",
            details={"session_id": session_id},
        )
    data = dict(row)
    results = _json_dict(data.get("results"))
    if results.get("kind") != "arena":
        raise NotFoundError(
            f"сессия {session_id} не является сессией арены",
            code="arena_session_not_found",
            details={"session_id": session_id, "kind": results.get("kind")},
        )
    data.setdefault("capital", results.get("capital", "0"))
    data.setdefault("note", results.get("note", ""))
    return _arena_dto(data)


@router.get(
    "/api/arena/sessions/{session_id}/results",
    response_model=ArenaResultsDto,
    summary="Результаты сессии арены",
    responses={
        404: {"description": "Сессия не найдена"},
        409: {"description": "Сессия ещё не завершена: результатов нет"},
    },
)
def arena_results(session_id: str) -> ArenaResultsDto:
    """Results are readable only for a ``succeeded`` arena session."""
    row = get_databases().models.query_one(
        "SELECT * FROM replay_sessions WHERE session_id=?", (session_id,)
    )
    if row is None:
        raise NotFoundError(
            f"сессия арены {session_id} не найдена",
            code="arena_session_not_found",
            details={"session_id": session_id},
        )
    data = dict(row)
    status = str(data.get("status") or "created")
    results = _json_dict(data.get("results"))
    if results.get("kind") != "arena":
        raise NotFoundError(
            f"сессия {session_id} не является сессией арены",
            code="arena_session_not_found",
            details={"session_id": session_id, "kind": results.get("kind")},
        )
    if status != "succeeded":
        raise ConflictError(
            "результаты доступны только после успешного завершения сессии",
            code="arena_results_not_ready",
            details={"status": status, "allowed": ["succeeded"]},
        )
    metrics = _json_dict(results.get("metrics"))
    return ArenaResultsDto(
        session_id=session_id,
        status=status,
        metrics=ArenaMetricsDto(
            net_pnl=str(metrics.get("net_pnl", "0.00")),
            net_pnl_pct=float(metrics.get("net_pnl_pct") or 0.0),
            max_drawdown=float(metrics.get("max_drawdown") or 0.0),
            turnover=float(metrics.get("turnover") or 0.0),
            trade_count=int(metrics.get("trade_count") or 0),
            fill_rate=float(metrics.get("fill_rate") or 0.0),
        ),
        equity=list(results.get("equity") or []),
        benchmarks=_json_dict(results.get("benchmarks")),
        warnings=[str(item) for item in results.get("warnings") or ()],
        generated_at=str(results.get("generated_at") or data.get("updated_at") or ""),
    )


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


def _replay_dto(session: R.ReplaySession) -> ReplaySessionDto:
    return ReplaySessionDto(**session.to_dict())


@router.post(
    "/api/v1/replay/sessions",
    status_code=201,
    response_model=ReplaySessionDto,
    summary="Открыть сессию исторического replay",
    responses={
        404: {"description": "Набор данных не найден"},
        422: {"description": "Некорректные границы или скорость"},
    },
)
def create_replay_session(payload: ReplayCreateRequest) -> JSONResponse:
    """Open a replay session whose clock starts at ``start``."""
    facts = manifest_facts(payload.dataset)
    if int(facts.get("instrument_count") or 0) <= 0:
        raise NotFoundError(
            f"набор данных {payload.dataset} не найден или пуст",
            code="dataset_not_found",
            details={"manifest_id": payload.dataset},
        )
    session = R.create_session(
        manifest_id=payload.dataset,
        start=payload.start,
        end=payload.end,
        model_id=payload.model_id,
        account_id=payload.account_id,
        interval_min=payload.interval_min,
        instrument_ids=payload.instrument_ids,
        speed=payload.speed,
    )
    return JSONResponse(status_code=201, content=_replay_dto(session).model_dump(mode="json"))


@router.post(
    "/api/v1/replay/{session_id}/control",
    response_model=ReplayControlDto,
    summary="Управление replay (play/pause/step/speed/reset/stop)",
    responses={
        404: {"description": "Сессия не найдена"},
        409: {"description": "Недопустимый переход состояния"},
        422: {"description": "Неизвестное действие или скорость"},
    },
)
def control_replay(session_id: str, payload: ReplayControlRequest) -> ReplayControlDto:
    """Advance or change the transport, then return the bars now visible."""
    session = R.control(session_id, action=payload.action, speed=payload.speed)
    bars: dict[str, Any] = {"rows": [], "count": 0, "withheld": 0}
    try:
        frame, _hash, _manifest = load_dataset_frame(session.manifest_id)
        bars = R.visible_bars(session, frame)
    except TraiderError as exc:
        # A replay whose dataset disappeared must still report its clock.
        bars = {
            "rows": [],
            "count": 0,
            "withheld": 0,
            "warning": f"данные недоступны: {exc.message}",
        }
    return ReplayControlDto(
        session=_replay_dto(session),
        bars=_strip_rows(bars),
        rule="available_at <= virtual_clock",
    )


@router.get(
    "/api/v1/replay/sessions",
    response_model=list[ReplaySessionDto],
    summary="Сессии replay",
)
def list_replay_sessions(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[ReplaySessionDto]:
    return [_replay_dto(session) for session in R.list_sessions(limit=limit, offset=offset)]


@router.get(
    "/api/v1/replay/{session_id}",
    response_model=ReplaySessionDto,
    summary="Одна сессия replay",
    responses={404: {"description": "Сессия не найдена"}},
)
def get_replay_session(session_id: str) -> ReplaySessionDto:
    return _replay_dto(R.get_session(session_id))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_bound(raw: str, field: str) -> datetime:
    try:
        value = from_iso(raw)
    except ValueError as exc:
        raise ValidationError(
            f"некорректная дата в поле {field}",
            code="invalid_datetime",
            field_errors=[FieldError(field=field, message="ISO-8601 UTC", code="invalid")],
        ) from exc
    if value.tzinfo is None:
        raise ValidationError(
            f"дата в поле {field} должна содержать часовой пояс",
            code="naive_datetime",
            field_errors=[FieldError(field=field, message="требуется UTC", code="invalid")],
        )
    return value.astimezone(UTC)


def _strip_rows(bars: dict[str, Any]) -> dict[str, Any]:
    """Keep a bounded preview; the full series is streamed elsewhere."""
    rows = bars.get("rows") or []
    limit = 500
    trimmed = rows[:limit] if isinstance(rows, list) else []
    payload = {**bars, "rows": trimmed}
    if isinstance(rows, list) and len(rows) > limit:
        payload["truncated"] = True
    return payload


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
    "ARENA_STATES",
    "ArenaCreateRequest",
    "ArenaResultsDto",
    "ArenaSessionDto",
    "ReplayControlRequest",
    "ReplayCreateRequest",
    "ReplaySessionDto",
    "router",
]

_ = (timedelta, utc_now)
