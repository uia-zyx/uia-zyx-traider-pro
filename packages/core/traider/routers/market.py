"""Market router: discovery, status, quotes.

Paths (spec §11 + §16)::

    POST /api/v1/market/discovery   -> 202 job (idempotency key optional)
    POST /api/v1/data/sync          -> 202 job (idempotency key optional)
    GET  /api/v1/market/status      -> catalog/coverage freshness, never fabricated
    GET  /api/v1/market/quotes      -> last known quotes with explicit staleness
    GET  /api/v1/market/orderbook   -> 503 provider_unavailable (no DOM in ISS history)

A quote is only ever derived from a stored bar or from the catalog. When no
recent enough bar exists the endpoint answers ``status="stale"`` with reasons —
it never invents a bid/ask.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import JSONResponse

from ..config import get_settings
from ..datastore import BarStore
from ..db import get_databases
from ..dto import ApiModel, StrictRequest
from ..errors import FieldError, ProviderUnavailableError, ValidationError
from ..jobs import get_job_manager, kind_of
from ..market.auto_refresh import (
    DEFAULT_SYNC_INTERVAL,
    last_closed_bar_at,
    pending_bar_sync,
    refresh_status,
)
from ..market.discovery import resolve_boards
from ..routers._common import run_idempotent
from ..timeutil import from_iso, to_iso, utc_now

router = APIRouter(prefix="/api/v1/market", tags=["market"])

#: A quote older than this (relative to the last usable bar) is reported stale.
QUOTE_MAX_AGE_MINUTES = 15


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


class DiscoveryRequest(StrictRequest):
    boards: list[str] | None = None
    force: bool = False


class SyncRequestDto(StrictRequest):
    interval_min: int = 1
    start_day: str | None = None
    end_day: str | None = None
    days: int | None = None
    instrument_ids: list[str] | None = None
    force: bool = False
    max_pages: int | None = None


class CatalogStatusDto(ApiModel):
    instruments: int
    updated_at: str | None = None
    age_seconds: int | None = None
    max_age_seconds: int
    last_run: dict[str, Any] | None = None


class CoverageStatusDto(ApiModel):
    partitions: int
    bars: int
    first_day: str | None = None
    last_day: str | None = None
    updated_at: str | None = None
    parquet_partitions: int
    checked_at: str


class MarketStatusDto(ApiModel):
    status: str
    catalog: CatalogStatusDto
    coverage: CoverageStatusDto
    last_closed_bar_at: str | None = None
    next_poll_after: str | None = None
    reasons: list[str]
    source: str
    source_delay_seconds: int
    auto_refresh_enabled: bool
    pending_sync: dict[str, Any] | None = None
    warnings: list[str] = []


class QuoteDto(ApiModel):
    instrument_id: str
    secid: str
    short_name: str
    board: str
    last: str | None = None
    bid: str | None = None
    ask: str | None = None
    currency: str = "RUB"
    lot_size: int = 1
    bar_ts: str | None = None
    available_at: str | None = None
    delay_seconds: int | None = None
    source: str = "moex-iss"
    status: str = "stale"
    reasons: list[str] = []


class QuotesResponse(ApiModel):
    status: str
    quotes: list[QuoteDto]
    reasons: list[str]
    requested: int
    returned: int
    next_cursor: str | None = None
    total: int | None = None
    as_of: str
    source: str = "moex-iss"
    source_delay_seconds: int
    next_poll_after: str | None = None


class InstrumentRowDto(ApiModel):
    instrument_id: str
    secid: str
    short_name: str
    board: str
    currency: str = "RUB"
    lot_size: int = 1
    trading_status: str = "unknown"
    has_bars: bool = False


class InstrumentSearchDto(ApiModel):
    items: list[InstrumentRowDto]
    total: int
    next_cursor: str | None = None
    query: str = ""


# ---------------------------------------------------------------------------
# Discovery / sync
# ---------------------------------------------------------------------------


@router.post(
    "/discovery",
    status_code=202,
    summary="Обновить рынок: получить справочник инструментов MOEX",
    responses={
        202: {"description": "Задача поставлена в очередь"},
        422: {"description": "Некорректный список режимов торгов"},
    },
)
async def start_discovery(
    request: Request,
    payload: DiscoveryRequest | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    body = payload or DiscoveryRequest()
    kind_of("market_discovery")
    boards = resolve_boards(body.boards)
    job_request = {"boards": list(boards), "trigger": "manual", "force": bool(body.force)}
    request_id = getattr(request.state, "request_id", "")

    def _submit() -> tuple[int, dict[str, Any]]:
        job = get_job_manager().submit(
            "market_discovery",
            job_request,
            priority=50,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )
        return 202, job

    if idempotency_key:
        async def _enqueue() -> tuple[int, dict[str, Any]]:
            return _submit()

        return await run_idempotent(
            scope="market:discovery",
            key=idempotency_key,
            payload=job_request,
            handler=_enqueue,
            what="market discovery",
        )
    _, created = _submit()
    return JSONResponse(status_code=202, content=created)


@router.post(
    "/sync",
    status_code=202,
    summary="Подготовить историю: инкрементальная загрузка баров",
)
async def start_sync(
    request: Request,
    payload: SyncRequestDto | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    from ..market.sync import SyncRequest

    body = payload or SyncRequestDto()
    parsed = SyncRequest.parse(body.model_dump(mode="json", exclude_none=True))
    job_request = {
        "interval_min": parsed.interval_min,
        "start_day": parsed.start_day.isoformat(),
        "end_day": parsed.end_day.isoformat(),
        "instrument_ids": parsed.instrument_ids,
        "force": parsed.force,
        "trigger": "manual",
    }
    request_id = getattr(request.state, "request_id", "")

    def _submit() -> tuple[int, dict[str, Any]]:
        job = get_job_manager().submit(
            "data_sync",
            job_request,
            priority=60,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )
        return 202, job

    if idempotency_key:
        async def _enqueue() -> tuple[int, dict[str, Any]]:
            return _submit()

        return await run_idempotent(
            scope="market:sync",
            key=idempotency_key,
            payload=job_request,
            handler=_enqueue,
            what="data sync",
        )
    _, created = _submit()
    return JSONResponse(status_code=202, content=created)


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


@router.get("/status", response_model=MarketStatusDto, summary="Состояние рынка и покрытия")
def market_status() -> MarketStatusDto:
    snapshot = refresh_status()
    warnings: list[str] = []
    if snapshot["status"] != "ok":
        warnings.append("Справочник требует обновления; котировки могут быть недоступны")

    try:
        plan = pending_bar_sync()
    except Exception:  # noqa: BLE001 - status must never fail the UI
        plan = None
    if plan is not None:
        warnings.append("Есть непокрытые торговые дни: доступна догрузка истории")

    return MarketStatusDto(
        status=snapshot["status"],
        catalog=CatalogStatusDto(**snapshot["catalog"]),
        coverage=CoverageStatusDto(**snapshot["coverage"]),
        last_closed_bar_at=snapshot["last_closed_bar_at"],
        next_poll_after=snapshot["next_poll_after"],
        reasons=list(snapshot["reasons"]),
        source=snapshot["source"],
        source_delay_seconds=snapshot["source_delay_seconds"],
        auto_refresh_enabled=bool(snapshot["auto_refresh_enabled"]),
        pending_sync=plan,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Quotes
# ---------------------------------------------------------------------------


@router.get("/quotes", response_model=QuotesResponse, summary="Последние известные котировки")
def market_quotes(
    instruments: str | None = Query(
        default=None, description="Идентификаторы инструментов через запятую"
    ),
    interval_min: int = Query(default=DEFAULT_SYNC_INTERVAL, ge=1, le=360),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None, description="Курсор следующей страницы"),
) -> QuotesResponse:
    settings = get_settings()
    store = BarStore(settings.parquet_root)
    market_db = get_databases().market
    as_of = utc_now()
    offset = _offset(cursor)

    requested_ids = [item.strip() for item in (instruments or "").split(",") if item.strip()]
    rows = _quote_candidates(market_db, requested_ids, limit=limit, offset=offset)
    total = _count_candidates(market_db, requested_ids)

    quotes: list[QuoteDto] = []
    last_bar_close = last_closed_bar_at(interval_min, now=as_of)
    reasons: list[str] = []
    fresh = 0

    for row in rows:
        instrument_id = str(row["instrument_id"])
        reasons_for_row: list[str] = []
        frame = store.read_bars(
            instrument_id,
            interval_min,
            start_day=(as_of - timedelta(days=5)).date(),
            end_day=as_of.date(),
            cutoff=to_iso(as_of),
        )
        last = None
        bar_ts: str | None = None
        available_at: str | None = None
        status = "stale"
        if frame.height > 0:
            tail = frame.tail(1)
            last_value = tail.get_column("close")[0]
            last = _decimal_string(last_value)
            bar_ts = to_iso(tail.get_column("ts")[0])
            available_at = to_iso(tail.get_column("available_at")[0])
            age_minutes = _age_minutes(available_at, as_of)
            if age_minutes is not None and age_minutes <= QUOTE_MAX_AGE_MINUTES:
                status = "ok"
                fresh += 1
            else:
                reasons_for_row.append(
                    f"Последний бар старше {QUOTE_MAX_AGE_MINUTES} мин: котировка не является актуальной"
                )
        else:
            reasons_for_row.append("Нет загруженных баров по инструменту")

        # A single stored close is *not* a two-sided market: no bid/ask is
        # invented. ``last`` is the only price that can honestly be reported.
        reasons_for_row.append("DOM недоступен в историческом ISS: bid/ask не публикуются")

        quotes.append(
            QuoteDto(
                instrument_id=instrument_id,
                secid=str(row["secid"]),
                short_name=str(row["short_name"] or ""),
                board=str(row["board"]),
                last=last,
                bid=None,
                ask=None,
                currency=str(row["currency"] or "RUB"),
                lot_size=int(row["lot_size"] or 1),
                bar_ts=bar_ts,
                available_at=available_at,
                delay_seconds=_source_delay_seconds(),
                source="moex-iss",
                status=status,
                reasons=reasons_for_row,
            )
        )

    if not rows:
        reasons.append(
            "Справочник пуст или инструменты не найдены: выполните «Обновить рынок»"
        )
    elif fresh == 0:
        reasons.append(
            "Ни одной свежей котировки: исторический источник не даёт реального времени"
        )

    return QuotesResponse(
        status="ok" if quotes and fresh == len(quotes) else "stale",
        quotes=quotes,
        reasons=reasons,
        requested=len(requested_ids) if requested_ids else total,
        returned=len(quotes),
        next_cursor=_next(offset, limit, total),
        total=total,
        as_of=to_iso(as_of),  # type: ignore[arg-type]
        source="moex-iss",
        source_delay_seconds=_source_delay_seconds(),
        next_poll_after=(
            to_iso(last_bar_close + timedelta(seconds=_source_delay_seconds()))
            if last_bar_close
            else None
        ),
    )


@router.get(
    "/instruments",
    response_model=InstrumentSearchDto,
    summary="Поиск инструментов MOEX по справочнику",
)
def market_instruments(
    q: str = Query(default="", description="Тикер, название или ISIN"),
    board: str | None = Query(default=None, description="Режим торгов, например TQBR"),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None, description="Курсор следующей страницы"),
) -> InstrumentSearchDto:
    """Search the discovered MOEX catalogue.

    Client-side filters over 500+ instruments are fragile, so the search runs on
    the server. Matching is case-insensitive for Cyrillic too (Python-side
    ``casefold``), and only the exact fields the catalogue really stores are
    returned — no invented prices or availability flags.
    """
    market_db = get_databases().market
    rows = market_db.query_all(
        "SELECT instrument_id, secid, short_name, board, currency, lot_size, trading_status"
        " FROM instruments ORDER BY secid, instrument_id"
    )
    needle = q.strip().casefold()
    if needle:
        rows = [
            row
            for row in rows
            if needle in str(row["secid"] or "").casefold()
            or needle in str(row["short_name"] or "").casefold()
            or needle in str(row["instrument_id"] or "").casefold()
            or needle in str(row["board"] or "").casefold()
        ]
    if board:
        wanted = board.strip().casefold()
        rows = [row for row in rows if str(row["board"] or "").casefold() == wanted]

    with_bars = {
        str(row["instrument_id"])
        for row in market_db.query_all(
            "SELECT DISTINCT instrument_id FROM bar_coverage WHERE interval_min=1"
        )
    }
    offset = _offset(cursor)
    page = rows[offset : offset + limit]
    items = [
        InstrumentRowDto(
            instrument_id=str(row["instrument_id"]),
            secid=str(row["secid"]),
            short_name=str(row["short_name"] or ""),
            board=str(row["board"] or ""),
            currency=str(row["currency"] or "RUB"),
            lot_size=int(row["lot_size"] or 1),
            trading_status=str(row["trading_status"] or "unknown"),
            has_bars=str(row["instrument_id"]) in with_bars,
        )
        for row in page
    ]
    return InstrumentSearchDto(
        items=items,
        total=len(rows),
        next_cursor=str(offset + limit) if offset + limit < len(rows) else None,
        query=q,
    )


@router.get(
    "/orderbook",
    summary="Биржевой стакан (недоступно для исторического источника)",
    responses={503: {"description": "DOM недоступен"}},
)
def market_orderbook(
    instrument: str = Query(description="Идентификатор инструмента"),
    depth: int = Query(default=10, ge=1, le=50),
) -> dict[str, Any]:
    """ISS historical has no DOM.

    The endpoint refuses instead of synthesising bids/asks: a fabricated
    orderbook would be indistinguishable from a real one downstream and would
    make paper execution look better than it is.
    """
    if not instrument or not instrument.strip():
        raise ValidationError(
            "instrument is required",
            code="invalid_instrument",
            field_errors=[_fe("instrument", "укажите идентификатор инструмента", "missing")],
        )
    raise ProviderUnavailableError(
        "Биржевой стакан (DOM) недоступен: исторический источник MOEX ISS не отдаёт "
        "заявки и их глубину. Показывать синтетические bid/ask нельзя — это исказило бы "
        "оценку исполнения. Используйте котировки последнего бара или подключите "
        "потоковый источник заявок.",
        code="provider_unavailable",
        details={
            "instrument": instrument.strip(),
            "depth": depth,
            "provider": "moex-iss",
            "capability": "orderbook",
            "reason": "issued_dom_not_available_in_iss_history",
            "alternatives": ["GET /api/v1/market/quotes"],
        },
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _quote_candidates(
    market_db: Any, instrument_ids: list[str], *, limit: int, offset: int
) -> list[Any]:
    if instrument_ids:
        placeholders = ",".join("?" for _ in instrument_ids)
        return market_db.query_all(
            "SELECT instrument_id, secid, short_name, board, currency, lot_size FROM instruments"
            f" WHERE instrument_id IN ({placeholders})"  # noqa: S608 - placeholders only
            " ORDER BY secid, instrument_id LIMIT ? OFFSET ?",
            (*instrument_ids, limit, offset),
        )
    return market_db.query_all(
        "SELECT instrument_id, secid, short_name, board, currency, lot_size FROM instruments"
        " ORDER BY secid, instrument_id LIMIT ? OFFSET ?",
        (limit, offset),
    )


def _count_candidates(market_db: Any, instrument_ids: list[str]) -> int:
    if instrument_ids:
        placeholders = ",".join("?" for _ in instrument_ids)
        return int(
            market_db.scalar(
                "SELECT COUNT(*) FROM instruments"
                f" WHERE instrument_id IN ({placeholders})",  # noqa: S608 - placeholders only
                instrument_ids,
            )
            or 0
        )
    return int(market_db.scalar("SELECT COUNT(*) FROM instruments") or 0)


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


def _next(offset: int, limit: int, total: int) -> str | None:
    candidate = offset + limit
    return str(candidate) if candidate < total else None


def _decimal_string(value: Any) -> str | None:
    if value is None:
        return None
    try:
        parsed = Decimal(repr(float(value)))
    except (TypeError, ValueError):
        return None
    if not parsed.is_finite():
        return None
    return format(parsed, "f")


def _age_minutes(iso_value: str | None, as_of: datetime) -> int | None:
    if not iso_value:
        return None
    try:
        moment = from_iso(iso_value)
    except ValueError:
        return None
    return int((as_of - moment).total_seconds() // 60)


def _source_delay_seconds() -> int:
    from ..market.resample import DEFAULT_SOURCE_DELAY

    return int(DEFAULT_SOURCE_DELAY.total_seconds())


def _fe(field: str, message: str, code: str = "invalid") -> FieldError:
    """Build one ``FieldError`` (keeps validation blocks readable)."""
    return FieldError(field=field, message=message, code=code)


__all__ = [
    "QUOTE_MAX_AGE_MINUTES",
    "router",
]
