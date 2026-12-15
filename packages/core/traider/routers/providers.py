"""Provider ingestion: start a MOEX dataset download.

Spec §15: ``POST /api/providers/moex-iss/datasets`` — «Скачать MOEX» is the
product's primary data-entry action. It validates the requested window and
enqueues a ``data_sync`` job, then returns the job handle so the UI can follow
progress over SSE.

Honesty rules:

* only the configured provider is accepted — an unknown id is a 422, not a
  silent fallback;
* the manifest id is returned only once the job has been accepted; a manifest
  row is written as ``preparing`` so the catalog never shows bars that do not
  exist yet;
* if the catalog is empty the endpoint says so explicitly instead of enqueuing a
  job that will do nothing.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

from ..config import get_settings
from ..db import get_databases
from ..dto import ApiModel, StrictRequest
from ..errors import FieldError, NotFoundError, ValidationError
from ..ids import new_id
from ..jobs import get_job_manager
from ..market.resample import VALID_INTERVALS
from ..timeutil import to_iso, utc_now
from ._common import run_idempotent

router = APIRouter(tags=["providers"])

PROVIDER_ID = "moex-iss"


class MoexDatasetRequest(StrictRequest):
    """Request body for ``POST /api/providers/moex-iss/datasets``."""

    instrument_ids: list[str] | None = None
    board: str | None = None
    interval_min: int = 5
    start_at: str | None = None
    end_at: str | None = None
    days: int | None = None
    mode: str | None = None
    name: str | None = None


class MoexDatasetResponse(ApiModel):
    dataset_id: str
    manifest_id: str
    job_id: str
    status: str
    interval_min: int
    start_day: str
    end_day: str
    instruments: int
    events_url: str
    message: str


def _parse_iso_day(raw: str | None, *, field: str) -> date | None:
    if raw is None or str(raw).strip() == "":
        return None
    text = str(raw).strip()
    # Accept both a plain date and a full timestamp (the UI sends ISO instants).
    for candidate in (text[:10],):
        try:
            return date.fromisoformat(candidate)
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        raise ValidationError(
            f"{field} must be an ISO date or timestamp",
            code="invalid_date",
            field_errors=[FieldError(field=field, message="ожидалась дата ISO", code="invalid")],
        ) from None


def _fe(field: str, message: str, code: str = "invalid") -> FieldError:
    return FieldError(field=field, message=message, code=code)


@router.post(
    f"/api/providers/{PROVIDER_ID}/datasets",
    response_model=MoexDatasetResponse,
    status_code=202,
    summary="Скачать историю MOEX в набор данных",
)
async def create_moex_dataset(
    payload: MoexDatasetRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    settings = get_settings()
    if payload.interval_min not in VALID_INTERVALS:
        raise ValidationError(
            f"interval {payload.interval_min} is not on the product grid",
            code="invalid_interval",
            field_errors=[
                _fe("interval_min", f"допустимо: {list(VALID_INTERVALS)}", "unsupported")
            ],
        )

    if payload.board is not None and str(payload.board).strip() == "":
        payload.board = None

    end_day = _parse_iso_day(payload.end_at, field="end_at")
    start_day = _parse_iso_day(payload.start_at, field="start_at")
    days = payload.days
    if start_day is None and days is not None and end_day is not None:
        start_day = date.fromordinal(end_day.toordinal() - max(1, int(days)) + 1)
    if end_day is None:
        from ..timeutil import utc_to_session_date

        end_day = utc_to_session_date(utc_now())
    if start_day is None:
        start_day = date.fromordinal(end_day.toordinal() - 4)
    if start_day > end_day:
        raise ValidationError(
            "start_at must not be after end_at",
            code="invalid_window",
            field_errors=[_fe("start_at", "начало позже конца", "invalid")],
        )

    market_db = get_databases().market
    catalog_count = int(market_db.scalar("SELECT COUNT(*) FROM instruments") or 0)
    if catalog_count == 0:
        raise ValidationError(
            "Справочник рынка пуст: сначала выполните обнаружение инструментов",
            code="catalog_empty",
            field_errors=[_fe("instrument_ids", "сначала обновите справочник рынка", "catalog_empty")],
            details={"action": "POST /api/v1/market/discovery"},
        )

    mode = (payload.mode or "incremental").strip().lower()
    if mode not in {"incremental", "full"}:
        raise ValidationError(
            f"режим {mode!r} не поддерживается",
            code="invalid_mode",
            field_errors=[_fe("mode", "допустимо: incremental, full")],
        )
    force = mode == "full"

    board = (payload.board or "").strip() or None
    if board is not None:
        known_boards = {
            str(row["board"])
            for row in market_db.query_all("SELECT DISTINCT board FROM instruments")
        }
        if board not in known_boards:
            raise ValidationError(
                f"доска {board!r} отсутствует в справочнике",
                code="unknown_board",
                field_errors=[
                    _fe("board", f"известные доски: {sorted(known_boards)[:10]}", "not_found")
                ],
                details={"known_boards": sorted(known_boards)},
            )

    instruments = list(payload.instrument_ids or [])
    if not instruments and board is not None:
        # A board-scoped download selects that board's instruments from the
        # catalog; without this the ``board`` field would be accepted and
        # silently ignored, which the spec forbids for provider options.
        rows = market_db.query_all(
            "SELECT instrument_id FROM instruments WHERE board=? ORDER BY instrument_id",
            (board,),
        )
        instruments = [str(row["instrument_id"]) for row in rows]
    if instruments:
        placeholders = ",".join("?" for _ in instruments)
        found = market_db.query_all(
            "SELECT instrument_id, board FROM instruments"
            f" WHERE instrument_id IN ({placeholders})",  # noqa: S608 - placeholders only
            instruments,
        )
        known = {str(row["instrument_id"]) for row in found}
        unknown = [item for item in instruments if item not in known]
        if unknown:
            raise ValidationError(
                "неизвестные инструменты",
                code="unknown_instruments",
                field_errors=[
                    _fe("instrument_ids", f"не найдены: {unknown[:5]}", "not_found")
                ],
                details={"unknown": unknown},
            )
        if board is not None:
            wrong_board = sorted(
                str(row["instrument_id"])
                for row in found
                if str(row["board"]) != board
            )
            if wrong_board:
                raise ValidationError(
                    "инструменты не относятся к выбранной доске",
                    code="instrument_board_mismatch",
                    field_errors=[
                        _fe("board", f"не на доске {board}: {wrong_board[:5]}", "mismatch")
                    ],
                    details={"board": board, "mismatched": wrong_board},
                )

    manifest_id = new_id("ds")

    async def _handler() -> tuple[int, dict[str, Any]]:
        job = get_job_manager().submit(
            "data_sync",
            {
                "instrument_ids": instruments or None,
                "interval_min": payload.interval_min,
                "start_day": start_day.isoformat(),
                "end_day": end_day.isoformat(),
                "force": force,
                "manifest_id": manifest_id,
            },
        )
        now = to_iso(utc_now())
        models_db = get_databases().models
        models_db.execute(
            """
            INSERT INTO dataset_manifests(
                manifest_id, name, symbol, source, interval_min, start_at, end_at,
                instruments, bar_count, content_hash, quality, coverage,
                availability, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                manifest_id,
                (payload.name or f"MOEX {start_day.isoformat()} — {end_day.isoformat()}").strip(),
                instruments[0] if len(instruments) == 1 else "",
                PROVIDER_ID,
                payload.interval_min,
                f"{start_day.isoformat()}T00:00:00Z",
                f"{end_day.isoformat()}T23:59:59Z",
                json.dumps(instruments),
                0,
                "",
                json.dumps({"status": "preparing", "source": PROVIDER_ID}),
                json.dumps({}),
                "unverified",
                now,
                now,
            ),
        )
        body = MoexDatasetResponse(
            dataset_id=manifest_id,
            manifest_id=manifest_id,
            job_id=str(job["job_id"]),
            status=str(job.get("status", "queued")),
            interval_min=payload.interval_min,
            start_day=start_day.isoformat(),
            end_day=end_day.isoformat(),
            instruments=len(instruments),
            events_url=f"/api/v1/jobs/{job['job_id']}/events",
            message=(
                "Задача загрузки поставлена в очередь. "
                "Прогресс доступен по SSE, данные появятся после завершения."
            ),
        )
        return 202, body.model_dump(mode="json")

    response = await run_idempotent(
        scope=f"provider:{PROVIDER_ID}:datasets",
        key=idempotency_key,
        payload=payload.model_dump(mode="json"),
        handler=_handler,
        what="MOEX dataset download",
    )
    _ = (settings, request)
    return response
