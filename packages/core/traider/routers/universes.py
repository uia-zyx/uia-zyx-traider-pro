"""Universe router.

Paths (spec §11)::

    POST /api/universes/build          -> build a saved universe from screener results
    GET  /api/universes                -> page of universes (stable ORDER BY)
    GET  /api/universes/{universe_id}  -> one universe with members and policy

``GET /api/v1/catalog/universes`` deliberately belongs to ``catalog.py``; this
module exposes the *saved* universes only.

Membership policy (spec §5): ``N`` positions and ``K`` candidates with
``K >= N`` and ``N`` in ``1..50``; the fixed ``Kmax`` dimension is stored in the
universe ``policy`` so a deployment can reproduce the slot layout. Content hash
makes the universe reproducible, and ``source_run_id`` always points at the
screener run it came from.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from ..db import get_databases
from ..dto import ApiModel, StrictRequest
from ..errors import FieldError, NotFoundError, ValidationError
from ..ids import content_hash, new_id
from ..screener.engine import load_run
from ..timeutil import to_iso, utc_now

router = APIRouter(prefix="/api/universes", tags=["universes"])

#: Hard bounds from the spec: N positions, K candidates.
MIN_POSITIONS = 1
MAX_POSITIONS = 50
MAX_CANDIDATES = 200


class UniverseBuildRequest(StrictRequest):
    run_id: str
    name: str | None = None
    positions: int | None = None
    candidates: int | None = None
    exclude: list[str] = []
    as_of: str | None = None


class UniverseMemberDto(ApiModel):
    instrument_id: str
    secid: str
    short_name: str = ""
    score: float = 0.0
    rank: int | None = None
    selection_reason: str = ""
    strategy: str = ""
    horizon_min: int = 0
    net_expectancy: float = 0.0
    max_drawdown: float = 0.0
    trade_count: int = 0


class UniverseDto(ApiModel):
    universe_id: str
    name: str
    as_of: str
    size: int
    k_candidates: int
    members: list[UniverseMemberDto]
    source_run_id: str | None = None
    policy: dict[str, Any]
    content_hash: str
    created_at: str
    warnings: list[str] = []


class UniverseListDto(ApiModel):
    items: list[UniverseDto]
    next_cursor: str | None = None
    total: int


def _admissible(
    rows: list[dict[str, Any]], *, positions: int, candidates: int
) -> list[dict[str, Any]]:
    """Rows that are genuinely admissible for entry, best first.

    The audit found ``eligible[:positions]``: after a manual exclusion the code
    just took the next N rows of the stored order, so an instrument the screener
    had itself rejected (zero trades, no score, costs not covered) was promoted
    into the universe. Zero scores were then resolved by instrument id, letting an
    alphabetically early ticker decide membership.

    A row is admissible when the screener gave it a real score, a non-zero trade
    count, an entry reason that is not an exclusion, **and** its measured edge is
    proven: the lower bound of the session-blocked mean per-trade result must
    exceed the full round-trip cost plus the buffer. "Sufficient" is required —
    a row whose edge could not be established ("Недостаточно данных") is not
    admitted, because an unknown edge is not evidence of one.
    """
    admissible: list[dict[str, Any]] = []
    for row in rows:
        score = row.get("score")
        if score is None:
            continue
        try:
            numeric = float(score)
        except (TypeError, ValueError):
            continue
        if numeric <= 0.0:
            continue
        if int(row.get("trade_count") or 0) <= 0:
            continue
        if str(row.get("selection_reason") or "").startswith("Недостаточно"):
            continue
        edge = row.get("edge")
        if isinstance(edge, dict) and edge.get("status") != "sufficient":
            # The screener measured an edge and it did not clear costs, or there
            # were too few independent sessions to conclude. Both are "not now".
            continue
        admissible.append(row)
    admissible.sort(
        key=lambda item: (
            -float(item.get("score") or 0.0),
            -float(item.get("net_expectancy") or 0.0),
            str(item.get("instrument_id") or ""),
        )
    )
    return admissible[:positions]


@router.post(
    "/build",
    status_code=201,
    summary="Сохранить набор инструментов из результата скринера",
    responses={
        201: {"description": "Набор создан"},
        404: {"description": "Запуск скринера не найден"},
        422: {"description": "Нарушены границы N/K"},
    },
)
def build_universe(payload: UniverseBuildRequest) -> JSONResponse:
    run = load_run(run_id=payload.run_id)
    if run is None:
        raise NotFoundError(
            f"запуск скринера {payload.run_id} не найден",
            code="screener_run_not_found",
            details={"run_id": payload.run_id},
        )
    if run["status"] not in {"complete", "empty"}:
        raise ValidationError(
            "нельзя построить набор по незавершённому запуску скринера",
            code="screener_run_incomplete",
            field_errors=[_fe("run_id", "дождитесь завершения запуска", "conflict")],
            details={"status": run["status"]},
        )

    positions = _resolve_positions(payload.positions, run)
    candidates = _resolve_candidates(payload.candidates, positions, run)

    excluded = {item.strip() for item in payload.exclude if item.strip()}
    rows = [item for item in run["results"] if isinstance(item, dict)]
    eligible = [item for item in rows if str(item.get("instrument_id")) not in excluded]
    members_source = _admissible(eligible, positions=positions, candidates=candidates)

    if not members_source:
        raise ValidationError(
            "в результате скринера нет допущенных к входу инструментов",
            code="empty_universe",
            details={"run_id": payload.run_id, "excluded": sorted(excluded)},
        )

    members = [_member(item) for item in members_source]
    as_of = payload.as_of or run["as_of"]
    policy = {
        "n_positions": positions,
        "k_candidates": candidates,
        "k_max": MAX_CANDIDATES,
        "selection": "top_by_score",
        "score_weights": (run.get("summary") or {}).get("scoring", {}).get("weights", {}),
        "strategy_policy": "фиксированные правила скринера",
        "excluded_instruments": sorted(excluded),
        "survivorship_bias": bool(
            (run.get("summary") or {}).get("survivorship_bias", True)
            or run.get("survivorship_bias", True)
        ),
        "source_run_status": run["status"],
        "as_of_source": run["as_of"],
    }
    digest_source = json.dumps(
        {
            "run_id": payload.run_id,
            "as_of": as_of,
            "members": [member.instrument_id for member in members],
            "policy": policy,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    universe_id = new_id("uni")
    created_at = to_iso(utc_now())
    warnings: list[str] = []
    if policy["survivorship_bias"]:
        warnings.append(
            "Состав построен из текущего справочника: исторический состав рынка недоступен "
            "(survivorship bias)"
        )
    if len(members) < positions:
        warnings.append(
            f"В наборе {len(members)} из {positions} запрошенных позиций: остальных кандидатов "
            "скринер не отобрал"
        )

    get_databases().models.execute(
        "INSERT INTO instrument_universes(universe_id, name, as_of, size, k_candidates, members,"
        " source_run_id, policy, content_hash, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            universe_id,
            payload.name or f"Набор {created_at[:10]}",
            as_of,
            len(members),
            candidates,
            json.dumps([member.model_dump(mode="json") for member in members], ensure_ascii=False),
            payload.run_id,
            json.dumps(policy, ensure_ascii=False),
            content_hash(digest_source),
            created_at,
        ),
    )

    dto = UniverseDto(
        universe_id=universe_id,
        name=payload.name or f"Набор {created_at[:10]}",
        as_of=as_of,
        size=len(members),
        k_candidates=candidates,
        members=members,
        source_run_id=payload.run_id,
        policy=policy,
        content_hash=content_hash(digest_source),
        created_at=created_at,
        warnings=warnings,
    )
    return JSONResponse(status_code=201, content=dto.model_dump(mode="json"))


@router.get("", response_model=UniverseListDto, summary="Сохранённые наборы инструментов")
def universes_index(
    limit: int = Query(default=50, ge=1, le=200, description="Размер страницы"),
    cursor: str | None = Query(default=None, description="Курсор следующей страницы"),
) -> UniverseListDto:
    offset = _offset(cursor)
    db = get_databases().models
    total = int(db.scalar("SELECT COUNT(*) FROM instrument_universes") or 0)
    rows = db.query_all(
        "SELECT * FROM instrument_universes ORDER BY created_at DESC, universe_id DESC"
        " LIMIT ? OFFSET ?",
        (limit, offset),
    )
    items = [_universe_dto(row) for row in rows]
    next_cursor = str(offset + limit) if offset + limit < total else None
    return UniverseListDto(items=items, next_cursor=next_cursor, total=total)


@router.get(
    "/{universe_id}",
    response_model=UniverseDto,
    summary="Состав сохранённого набора",
    responses={404: {"description": "Набор не найден"}},
)
def universe_detail(universe_id: str) -> UniverseDto:
    row = get_databases().models.query_one(
        "SELECT * FROM instrument_universes WHERE universe_id=?", (universe_id,)
    )
    if row is None:
        raise NotFoundError(
            f"набор {universe_id} не найден",
            code="universe_not_found",
            details={"universe_id": universe_id},
        )
    return _universe_dto(row)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_positions(requested: int | None, run: dict[str, Any]) -> int:
    positions = int(requested if requested is not None else run.get("positions") or 5)
    if positions < MIN_POSITIONS or positions > MAX_POSITIONS:
        raise ValidationError(
            f"positions must be between {MIN_POSITIONS} and {MAX_POSITIONS}",
            code="invalid_positions",
            field_errors=[_fe("positions", f"допустимо от {MIN_POSITIONS} до {MAX_POSITIONS}")],
        )
    return positions


def _resolve_candidates(requested: int | None, positions: int, run: dict[str, Any]) -> int:
    params = run.get("params") or {}
    default = int(params.get("candidates") or max(positions, positions * 4))
    candidates = int(requested if requested is not None else default)
    if candidates < positions:
        raise ValidationError(
            "candidates must be >= positions",
            code="invalid_candidates",
            field_errors=[_fe("candidates", "K не может быть меньше N")],
        )
    if candidates > MAX_CANDIDATES:
        raise ValidationError(
            f"candidates must be <= {MAX_CANDIDATES}",
            code="invalid_candidates",
            field_errors=[_fe("candidates", f"не более {MAX_CANDIDATES}")],
        )
    return candidates


def _member(row: dict[str, Any]) -> UniverseMemberDto:
    return UniverseMemberDto(
        instrument_id=str(row.get("instrument_id", "")),
        secid=str(row.get("secid", "")),
        short_name=str(row.get("short_name") or ""),
        score=float(row.get("score") or 0.0),
        rank=row.get("rank"),
        selection_reason=str(row.get("selection_reason") or ""),
        strategy=str(row.get("strategy") or ""),
        horizon_min=int(row.get("horizon_min") or 0),
        net_expectancy=float(row.get("net_expectancy") or 0.0),
        max_drawdown=float(row.get("max_drawdown") or 0.0),
        trade_count=int(row.get("trade_count") or 0),
    )


def _universe_dto(row: Any) -> UniverseDto:
    data = dict(row)
    members_raw = data.get("members") or "[]"
    policy_raw = data.get("policy") or "{}"
    try:
        members_payload = json.loads(members_raw) if isinstance(members_raw, str) else members_raw
    except json.JSONDecodeError:
        members_payload = []
    try:
        policy = json.loads(policy_raw) if isinstance(policy_raw, str) else policy_raw
    except json.JSONDecodeError:
        policy = {}
    members = [_member(item) for item in members_payload if isinstance(item, dict)]
    warnings: list[str] = []
    if policy.get("survivorship_bias"):
        warnings.append("Исторический состав рынка недоступен: возможен survivorship bias")
    return UniverseDto(
        universe_id=str(data["universe_id"]),
        name=str(data["name"]),
        as_of=str(data["as_of"]),
        size=int(data.get("size") or len(members)),
        k_candidates=int(data.get("k_candidates") or 0),
        members=members,
        source_run_id=data.get("source_run_id"),
        policy=policy if isinstance(policy, dict) else {},
        content_hash=str(data.get("content_hash") or ""),
        created_at=str(data["created_at"]),
        warnings=warnings,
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


def _fe(field: str, message: str, code: str = "invalid") -> FieldError:
    """Build one ``FieldError`` (keeps validation blocks readable)."""
    return FieldError(field=field, message=message, code=code)


__all__ = [
    "MAX_CANDIDATES",
    "MAX_POSITIONS",
    "MIN_POSITIONS",
    "UniverseBuildRequest",
    "UniverseDto",
    "router",
]
