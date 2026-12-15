"""Replay sessions: a virtual clock that can never reveal the future.

The controlling invariant is absolute and checked on every read::

    returned bars: available_at <= virtual_clock

Not ``ts <= clock`` — ``available_at`` is the moment the bar became usable, so a
60-second source delay still hides the in-progress candle. :func:`visible_bars`
filters on that field and records the count it withheld, so a UI can show "N
bars hidden by the replay clock" instead of silently looking complete.

Sessions persist to ``replay_sessions``; ticks advance the clock by one bar
interval per ``step`` and never past the session end.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Sequence

import polars as pl

from ..db import Database, get_databases
from ..errors import ConflictError, NotFoundError, ValidationError
from ..ids import session_id as new_session_id
from ..timeutil import from_iso, to_iso, utc_now

REPLAY_IMPL_VERSION = "3"
STATES = ("created", "playing", "paused", "finished", "stopped")
SPEEDS = (0.5, 1.0, 2.0, 4.0, 8.0, 16.0)
CONTROLS = ("play", "pause", "step", "speed", "reset", "stop")


@dataclass(slots=True)
class ReplaySession:
    """Mirror of one ``replay_sessions`` row plus the resolved clock."""

    session_id: str
    manifest_id: str
    model_id: str
    start: datetime
    end: datetime
    virtual_clock: datetime
    interval_min: int = 5
    speed: float = 1.0
    state: str = "created"
    playing: bool = False
    account_id: str = ""
    instrument_ids: tuple[str, ...] = ()
    bars_visible: int = 0
    results: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "manifest_id": self.manifest_id,
            "model_id": self.model_id,
            "status": self.state,
            "state": self.state,
            "playing": bool(self.playing),
            "clock": to_iso(self.virtual_clock),
            "virtual_clock": to_iso(self.virtual_clock),
            "start": to_iso(self.start),
            "end": to_iso(self.end),
            "interval_min": int(self.interval_min),
            "speed": float(self.speed),
            "account_id": self.account_id,
            "instrument_ids": list(self.instrument_ids),
            "bars_visible": int(self.bars_visible),
            "results": dict(self.results),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "detail": dict(self.detail),
        }


def _db() -> Database:
    """``replay_sessions`` lives in the models database (see schema.py)."""
    return get_databases().models


def create_session(
    *,
    manifest_id: str,
    start: str | datetime,
    end: str | datetime,
    model_id: str = "",
    account_id: str = "",
    interval_min: int = 5,
    instrument_ids: Sequence[str] = (),
    speed: float = 1.0,
) -> ReplaySession:
    """Open a replay session; the clock starts at ``start``, not before it."""
    if not manifest_id or not manifest_id.strip():
        raise ValidationError(
            "не выбран набор данных для replay",
            code="missing_manifest",
            field_errors=[{"field": "dataset", "message": "required", "code": "required"}],
        )
    start_at = from_iso(start) if isinstance(start, str) else start
    end_at = from_iso(end) if isinstance(end, str) else end
    if start_at.tzinfo is None or end_at.tzinfo is None:
        raise ValidationError(
            "границы replay должны быть в UTC",
            code="naive_replay_bounds",
        )
    if end_at <= start_at:
        raise ValidationError(
            "окончание replay должно быть позже начала",
            code="invalid_replay_bounds",
            field_errors=[{"field": "end", "message": "must be after start", "code": "invalid"}],
        )
    if interval_min <= 0:
        raise ValidationError(
            "интервал replay должен быть положительным",
            code="invalid_interval",
        )
    if speed not in SPEEDS:
        raise ValidationError(
            f"недопустимая скорость replay: {speed}",
            code="invalid_speed",
            field_errors=[
                {"field": "speed", "message": f"допустимо: {list(SPEEDS)}", "code": "invalid"}
            ],
        )
    now = to_iso(utc_now())
    session = ReplaySession(
        session_id=new_session_id(),
        manifest_id=manifest_id.strip(),
        model_id=model_id,
        start=start_at,
        end=end_at,
        virtual_clock=start_at,
        interval_min=int(interval_min),
        speed=float(speed),
        state="created",
        playing=False,
        account_id=account_id,
        instrument_ids=tuple(str(item) for item in instrument_ids),
        created_at=now,
        updated_at=now,
        detail={"impl_version": REPLAY_IMPL_VERSION, "clock_rule": "available_at <= virtual_clock"},
    )
    _persist(session)
    return session


def _persist(session: ReplaySession) -> None:
    db = _db()
    payload = {
        "speed": session.speed,
        "account_id": session.account_id,
        "instrument_ids": list(session.instrument_ids),
        "bars_visible": session.bars_visible,
        "interval_min": session.interval_min,
        **session.detail,
    }
    results = json.dumps(session.results)
    with db.transaction() as tx:
        existing = tx.execute(
            "SELECT session_id FROM replay_sessions WHERE session_id=?", (session.session_id,)
        ).fetchone()
        if existing is None:
            tx.execute(
                """
                INSERT INTO replay_sessions(session_id, model_id, manifest_id, status, clock, start_at,
                                            end_at, speed, playing, account_id, results, created_at,
                                            updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    session.session_id,
                    session.model_id,
                    session.manifest_id,
                    session.state,
                    to_iso(session.virtual_clock),
                    to_iso(session.start),
                    to_iso(session.end),
                    float(session.speed),
                    1 if session.playing else 0,
                    session.account_id or None,
                    results,
                    session.created_at,
                    session.updated_at,
                ),
            )
        else:
            tx.execute(
                """
                UPDATE replay_sessions
                   SET status=?, clock=?, start_at=?, end_at=?, speed=?, playing=?, account_id=?,
                       results=?, updated_at=?
                 WHERE session_id=?
                """,
                (
                    session.state,
                    to_iso(session.virtual_clock),
                    to_iso(session.start),
                    to_iso(session.end),
                    float(session.speed),
                    1 if session.playing else 0,
                    session.account_id or None,
                    results,
                    session.updated_at,
                    session.session_id,
                ),
            )
    _ = payload


def _row_to_session(row: Any) -> ReplaySession:
    results = json.loads(row["results"] or "{}")
    started = row["start_at"] or row["clock"] or row["created_at"]
    finished = row["end_at"] or started
    detail = {
        key: value
        for key, value in results.items()
        if key in {"impl_version", "clock_rule"}
    }
    return ReplaySession(
        session_id=str(row["session_id"]),
        manifest_id=str(row["manifest_id"] or ""),
        model_id=str(row["model_id"] or ""),
        start=from_iso(str(started)),
        end=from_iso(str(finished)),
        virtual_clock=from_iso(str(row["clock"] or started)),
        interval_min=int(results.get("interval_min", 5)),
        speed=float(row["speed"] if row["speed"] is not None else 1.0),
        state=str(row["status"]),
        playing=bool(row["playing"]),
        account_id=str(row["account_id"] or ""),
        instrument_ids=tuple(str(item) for item in results.get("instrument_ids") or ()),
        bars_visible=int(results.get("bars_visible", 0)),
        results=results,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        detail=detail,
    )


def get_session(session_id: str) -> ReplaySession:
    db = _db()
    row = db.query_one("SELECT * FROM replay_sessions WHERE session_id=?", (session_id,))
    if row is None:
        raise NotFoundError(
            f"replay-сессия {session_id!r} не найдена",
            code="replay_session_not_found",
        )
    return _row_to_session(row)


def _advance(session: ReplaySession, *, ticks: int = 1) -> ReplaySession:
    step = timedelta(minutes=session.interval_min) * max(0, ticks)
    candidate = session.virtual_clock + step
    if candidate >= session.end:
        session.virtual_clock = session.end
        session.state = "finished"
        session.playing = False
    else:
        session.virtual_clock = candidate
    session.updated_at = to_iso(utc_now())
    _persist(session)
    return session


def control(session_id: str, *, action: str, speed: float | None = None) -> ReplaySession:
    """Apply a transport control; illegal transitions are structured conflicts."""
    if action not in CONTROLS:
        raise ValidationError(
            f"неизвестное управляющее действие {action!r}",
            code="unknown_replay_control",
            field_errors=[
                {"field": "action", "message": f"допустимо: {list(CONTROLS)}", "code": "unknown"}
            ],
        )
    session = get_session(session_id)
    if action == "play":
        if session.state == "finished":
            raise ConflictError(
                "replay уже дошёл до конца: перемотайте сессию (reset)",
                code="replay_finished",
            )
        session.state = "playing"
        session.playing = True
    elif action == "pause":
        if session.state != "playing" or not session.playing:
            raise ConflictError(
                "останавливать можно только идущий replay",
                code="replay_not_playing",
                details={"state": session.state},
            )
        session.state = "paused"
        session.playing = False
    elif action == "step":
        if session.playing:
            raise ConflictError(
                "пошаговый режим недоступен во время воспроизведения: сначала pause",
                code="replay_playing",
            )
        session.state = "paused"
        session.playing = False
        session = _advance(session, ticks=1)
        return session
    elif action == "speed":
        if speed is None or speed not in SPEEDS:
            raise ValidationError(
                f"недопустимая скорость {speed!r}",
                code="invalid_speed",
                field_errors=[
                    {"field": "speed", "message": f"допустимо: {list(SPEEDS)}", "code": "invalid"}
                ],
            )
        session.speed = float(speed)
    elif action == "reset":
        session.virtual_clock = session.start
        session.state = "created"
        session.playing = False
    elif action == "stop":
        session.state = "stopped"
        session.playing = False
    session.updated_at = to_iso(utc_now())
    _persist(session)
    return session


def visible_bars(
    session: ReplaySession,
    frame: pl.DataFrame,
    *,
    instrument_id: str | None = None,
) -> dict[str, Any]:
    """Return only bars knowable at the session clock.

    The filter is on ``available_at``; ``withheld`` reports how many rows existed
    but were suppressed, so a client can display the guard instead of guessing.
    """
    if frame.height == 0:
        return {"rows": [], "count": 0, "withheld": 0, "virtual_clock": to_iso(session.virtual_clock)}
    if "available_at" not in frame.columns:
        raise ValidationError(
            "кадр баров не содержит available_at: причинность проверить невозможно",
            code="missing_available_at",
        )
    selected = frame
    if instrument_id is not None:
        if "instrument_id" in frame.columns:
            selected = frame.filter(pl.col("instrument_id") == instrument_id)
    column = "available_at"
    if selected.schema[column] == pl.Utf8:
        selected = selected.with_columns(
            pl.col(column).str.to_datetime(time_unit="us", time_zone="UTC", strict=False)
        )
    clock = session.virtual_clock
    visible = selected.filter(pl.col(column).is_not_null() & (pl.col(column) <= clock))
    withheld = selected.height - visible.height
    rows = visible.sort([column]).to_dicts()
    return {
        "rows": rows,
        "count": len(rows),
        "withheld": int(withheld),
        "virtual_clock": to_iso(clock),
        "rule": "available_at <= virtual_clock",
    }


def assert_no_future(session: ReplaySession, rows: Sequence[dict[str, Any]]) -> None:
    """Raise :class:`ValidationError` if any row is from the wall-clock future."""
    for index, row in enumerate(rows):
        raw = row.get("available_at")
        if raw is None:
            raise ValidationError(
                "строка без available_at не может быть показана в replay",
                code="missing_available_at",
                details={"row": index},
            )
        moment = from_iso(str(raw)) if not isinstance(raw, datetime) else raw
        if moment > session.virtual_clock:
            raise ValidationError(
                "replay попытался отдать бар из будущего",
                code="replay_future_leak",
                details={
                    "row": index,
                    "available_at": to_iso(moment),
                    "virtual_clock": to_iso(session.virtual_clock),
                },
            )


def list_sessions(*, limit: int = 50, offset: int = 0) -> list[ReplaySession]:
    db = _db()
    rows = db.query_all(
        "SELECT * FROM replay_sessions ORDER BY created_at DESC, session_id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )
    return [_row_to_session(row) for row in rows]


def count_sessions() -> int:
    db = _db()
    return int(db.scalar("SELECT COUNT(*) FROM replay_sessions") or 0)


# ---------------------------------------------------------------------------
# Job handler (kind ``replay_session``)
# ---------------------------------------------------------------------------


def run_replay_job(ctx: Any) -> dict[str, Any]:
    """Advance a replay session one tick and report the bars now visible.

    The job never advances a paused session and never walks past ``end``: a
    replay that has finished stays finished and reports that explicitly, instead
    of silently looping or emitting bars from the future.
    """
    request = dict(getattr(ctx, "request", {}) or {})
    session_id = str(request.get("session_id") or "").strip()
    if not session_id:
        raise ValidationError(
            "не указана replay-сессия",
            code="missing_session_id",
            field_errors=[
                {"field": "session_id", "message": "required", "code": "required"}
            ],
        )
    ctx.progress(0.1, stage="session", message="Загрузка replay-сессии")
    session = get_session(session_id)
    if session.state == "finished":
        ctx.progress(1.0, stage="done", message="Replay уже завершён")
        return {
            "session": session.to_dict(),
            "advanced": False,
            "reason": "replay_finished",
            "visible": {"count": 0, "withheld": 0},
        }
    if session.state == "stopped":
        ctx.progress(1.0, stage="done", message="Replay остановлен")
        return {
            "session": session.to_dict(),
            "advanced": False,
            "reason": "replay_stopped",
            "visible": {"count": 0, "withheld": 0},
        }
    ticks = max(1, int(request.get("ticks") or 1))
    if session.state != "playing":
        # A job tick on a non-playing session is a no-op, not a hidden play.
        ctx.progress(1.0, stage="done", message="Replay не воспроизводится")
        return {
            "session": session.to_dict(),
            "advanced": False,
            "reason": "not_playing",
            "visible": {"count": 0, "withheld": 0},
        }
    ctx.progress(0.5, stage="advance", message="Сдвиг виртуальных часов")
    session = _advance(session, ticks=ticks)
    ctx.check_cancelled()
    visible: dict[str, Any] = {"count": 0, "withheld": 0}
    try:
        from .trainer import load_dataset_frame

        frame, _hash, _manifest = load_dataset_frame(session.manifest_id)
        visible = visible_bars(session, frame)
        assert_no_future(session, visible.get("rows") or [])
    except NotFoundError:
        visible = {"count": 0, "withheld": 0, "note": "набор данных недоступен"}
    ctx.progress(1.0, stage="done", message="Тик replay выполнен")
    return {
        "session": session.to_dict(),
        "advanced": True,
        "ticks": ticks,
        "visible": {
            "count": int(visible.get("count") or 0),
            "withheld": int(visible.get("withheld") or 0),
        },
        "rule": "available_at <= virtual_clock",
    }


def register() -> None:
    """Register the ``replay_session`` handler (idempotent)."""
    from ..jobs import register_handler

    register_handler("replay_session", run_replay_job)


__all__ = [
    "CONTROLS",
    "REPLAY_IMPL_VERSION",
    "SPEEDS",
    "STATES",
    "ReplaySession",
    "assert_no_future",
    "control",
    "count_sessions",
    "create_session",
    "get_session",
    "list_sessions",
    "register",
    "run_replay_job",
    "visible_bars",
]
