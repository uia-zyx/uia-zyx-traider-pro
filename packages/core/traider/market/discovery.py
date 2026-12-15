"""Instrument catalog discovery from MOEX ISS boards.

Contract
--------
``run_discovery`` is the ``market_discovery`` job handler. It reads the ISS
``securities`` block for a configurable set of boards (default: the three liquid
equity boards ``TQBR``/``TQTF``/``TQIF``), upserts every row into
``instruments`` keyed by :func:`traider.ids.instrument_id` and records one
``discovery_runs`` row plus the ``discovery_state`` watermark that
:mod:`traider.market.auto_refresh` consults.

Honesty rules implemented here (spec §4):

* a new instrument is stored with ``availability='unverified'`` and is *never*
  promoted to ``verified`` by discovery — attestation is a separate, explicit
  action;
* a board failure never aborts the remaining boards; every failure is written to
  ``discovery_runs.detail`` and the run is only marked ``failed`` when *all*
  boards failed (a partial catalog is never reported as a success);
* ``trading_status`` is taken from the ISS ``STATUS`` column when the source
  provides it, otherwise it stays ``unknown`` instead of being guessed.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from ..db import Database, get_databases
from ..errors import FieldError, ProviderUnavailableError, TraiderError, ValidationError
from ..ids import instrument_id as make_instrument_id
from ..ids import new_id
from ..jobs import JobContext
from ..timeutil import to_iso, utc_now
from .iss import MoexClient, rows_to_dicts

#: Liquid equity boards imported by default. Duplicates are collapsed.
DEFAULT_BOARDS: tuple[str, ...] = ("TQBR", "TQTF", "TQIF")

#: Name of the ``discovery_state`` row holding the catalog watermark.
CATALOG_STATE_KEY = "catalog"

#: ISS boards are short uppercase alphanumeric codes.
_BOARD_RE = re.compile(r"^[A-Z0-9]{2,12}$")

#: Columns we persist explicitly. Everything else is kept in ``raw``.
_KNOWN_COLUMNS = (
    "SECID",
    "BOARDID",
    "SHORTNAME",
    "LOTSIZE",
    "DECIMALS",
    "SECNAME",
    "MINSTEP",
    "ISSUESIZE",
    "ISIN",
    "CURRENCYID",
    "LISTLEVEL",
    "SECTYPE",
    "STATUS",
)


def price_to_string(value: Any, *, default: str = "0") -> str:
    """Render an ISS numeric value as an exact decimal string.

    ISS returns prices/ticks as JSON floats. ``repr`` of a Python float is the
    shortest round-trip representation, so converting through ``Decimal`` keeps
    the exact value the source sent instead of a re-formatted approximation.
    """
    if value is None or value == "":
        return default
    try:
        if isinstance(value, Decimal):
            parsed = value
        elif isinstance(value, bool):
            return default
        elif isinstance(value, float):
            parsed = Decimal(repr(value))
        else:
            parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return default
    if not parsed.is_finite():
        return default
    return format(parsed, "f")


def default_client() -> MoexClient:
    """Indirection so tests can monkeypatch the ISS client without network."""
    return MoexClient()


def resolve_boards(raw: Any) -> tuple[str, ...]:
    """Validate and de-duplicate a caller-supplied board list (order kept)."""
    if raw is None or raw == []:
        return DEFAULT_BOARDS
    if isinstance(raw, str):
        candidates: list[Any] = [part for part in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        candidates = list(raw)
    else:
        raise ValidationError(
            "boards must be a list of MOEX board codes",
            code="invalid_boards",
            field_errors=[_fe("boards", "ожидался список кодов режимов")],
        )
    ordered: list[str] = []
    for candidate in candidates:
        if not isinstance(candidate, str):
            raise ValidationError(
                "board code must be a string",
                code="invalid_boards",
                field_errors=[_fe("boards", "код режима должен быть строкой")],
            )
        cleaned = candidate.strip().upper()
        if not _BOARD_RE.match(cleaned):
            raise ValidationError(
                f"invalid MOEX board code {candidate!r}",
                code="invalid_boards",
                field_errors=[_fe("boards", "некорректный код режима торгов")],
            )
        if cleaned not in ordered:
            ordered.append(cleaned)
    if not ordered:
        return DEFAULT_BOARDS
    return tuple(ordered)


def run_discovery(ctx: JobContext) -> dict[str, Any]:
    """Import/refresh the instrument catalog. Job kind ``market_discovery``."""
    market_db = get_databases().market
    request = ctx.request or {}
    boards = resolve_boards(request.get("boards"))
    run_id = new_id("disc")
    started = utc_now()

    market_db.execute(
        "INSERT INTO discovery_runs(run_id, job_id, status, started_at, boards, detail)"
        " VALUES(?,?,?,?,?,?)",
        (run_id, ctx.job_id, "running", to_iso(started), json.dumps(list(boards)), json.dumps({})),
    )

    client = default_client()
    existing_ids = _existing_instrument_ids(market_db, boards)
    board_reports: list[dict[str, Any]] = []
    seen = 0
    created = 0
    updated = 0
    failures = 0

    for index, board in enumerate(boards):
        ctx.check_cancelled()
        try:
            block = client.fetch_securities(board=board)
            rows = rows_to_dicts(block)
        except (TraiderError, Exception) as exc:  # noqa: BLE001 - one board must not abort the rest
            failures += 1
            board_reports.append(
                {
                    "board": board,
                    "ok": False,
                    "rows": 0,
                    "new": 0,
                    "updated": 0,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            ctx.log(f"обнаружение {board}: ошибка источника — {exc}", level="warn")
            ctx.progress(
                (index + 1) / len(boards),
                stage="Обнаружение",
                message=f"{board}: ошибка, продолжаем",
            )
            continue

        new_count, updated_count = _upsert_rows(
            market_db, rows=rows, board=board, observed_at=to_iso(started)
        )
        seen += len(rows)
        created += new_count
        updated += updated_count
        board_reports.append(
            {"board": board, "ok": True, "rows": len(rows), "new": new_count, "updated": updated_count}
        )
        ctx.progress(
            (index + 1) / len(boards),
            stage="Обнаружение",
            message=f"{board}: найдено {len(rows)} инструментов",
        )

    ok_boards = [report for report in board_reports if report["ok"]]
    if not ok_boards:
        detail = {
            "boards": board_reports,
            "instruments_seen": 0,
            "note": "Ни один режим торгов MOEX ISS не ответил",
        }
        _finish_run(
            market_db,
            run_id=run_id,
            status="failed",
            finished=utc_now(),
            seen=0,
            created=0,
            updated=0,
            error="MOEX ISS недоступен: не удалось получить список инструментов",
            detail=detail,
        )
        raise ProviderUnavailableError(
            "MOEX ISS недоступен: список инструментов не получен",
            code="moex_unavailable",
            details={"run_id": run_id, "boards": list(boards)},
        )

    status = "complete" if not failures else "partial"
    detail = {
        "boards": board_reports,
        "failed_boards": failures,
        "seen": seen,
        "new": created,
        "updated": updated,
        "existing_before": len(existing_ids),
        "availability_policy": "unverified: аттестация выполняется отдельным действием",
        "trading_status_source": "ISS STATUS column when present, else 'unknown'",
    }
    finished = utc_now()
    _finish_run(
        market_db,
        run_id=run_id,
        status=status,
        finished=finished,
        seen=seen,
        created=created,
        updated=updated,
        error=None if not failures else f"часть режимов торгов недоступна: {failures}",
        detail=detail,
    )
    _write_catalog_state(market_db, run_id=run_id, status=status, updated=finished, boards=boards)

    return {
        "run_id": run_id,
        "status": status,
        "boards": list(boards),
        "instruments_seen": seen,
        "instruments_new": created,
        "instruments_updated": updated,
        "failed_boards": failures,
        "errors": [report["error"] for report in board_reports if not report["ok"]],
        "availability": "unverified",
        "finished_at": to_iso(finished),
    }


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------


def _existing_instrument_ids(market_db: Database, boards: tuple[str, ...]) -> set[str]:
    placeholders = ",".join("?" for _ in boards)
    rows = market_db.query_all(
        "SELECT instrument_id FROM instruments"  # noqa: S608 - placeholders only
        f" WHERE board IN ({placeholders})",
        boards,
    )
    return {str(row["instrument_id"]) for row in rows}


def _upsert_rows(
    market_db: Database, *, rows: list[dict[str, Any]], board: str, observed_at: str
) -> tuple[int, int]:
    """Insert or update one board's securities. Returns ``(new, updated)``."""
    new_count = 0
    updated_count = 0
    sql = """
        INSERT INTO instruments(
            instrument_id, secid, board, engine, market, short_name, name, isin, currency,
            lot_size, price_step, min_step, trading_status, list_level, issue_size,
            source, availability, discovered_at, updated_at, raw
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(instrument_id) DO UPDATE SET
            short_name=excluded.short_name,
            name=excluded.name,
            isin=excluded.isin,
            currency=excluded.currency,
            lot_size=excluded.lot_size,
            price_step=excluded.price_step,
            min_step=excluded.min_step,
            list_level=excluded.list_level,
            issue_size=excluded.issue_size,
            updated_at=excluded.updated_at,
            raw=excluded.raw,
            trading_status=CASE
                WHEN excluded.trading_status = 'unknown' THEN instruments.trading_status
                ELSE excluded.trading_status
            END,
            availability=instruments.availability
    """
    with market_db.transaction() as tx:
        for row in rows:
            secid = _text(row.get("SECID"))
            if not secid:
                continue
            row_board = _text(row.get("BOARDID")) or board
            iid = make_instrument_id(secid, row_board)
            exists = tx.execute(
                "SELECT 1 FROM instruments WHERE instrument_id=?", (iid,)
            ).fetchone()
            tx.execute(
                sql,
                (
                    iid,
                    secid,
                    row_board,
                    "stock",
                    "shares",
                    _text(row.get("SHORTNAME")),
                    _text(row.get("SECNAME")),
                    _text(row.get("ISIN")),
                    _text(row.get("CURRENCYID")) or "RUB",
                    _int(row.get("LOTSIZE"), default=1),
                    price_to_string(row.get("MINSTEP"), default="0.01"),
                    price_to_string(row.get("MINSTEP"), default="0.01"),
                    _text(row.get("STATUS")) or "unknown",
                    _int_or_none(row.get("LISTLEVEL")),
                    price_to_string(row.get("ISSUESIZE"), default="0"),
                    "moex-iss",
                    "unverified",
                    observed_at,
                    observed_at,
                    json.dumps(_raw_payload(row), ensure_ascii=False, default=str),
                ),
            )
            if exists is None:
                new_count += 1
            else:
                updated_count += 1
    return new_count, updated_count


def _finish_run(
    market_db: Database,
    *,
    run_id: str,
    status: str,
    finished: datetime,
    seen: int,
    created: int,
    updated: int,
    error: str | None,
    detail: dict[str, Any],
) -> None:
    market_db.execute(
        "UPDATE discovery_runs SET status=?, finished_at=?, instruments_seen=?,"
        " instruments_new=?, instruments_updated=?, error=?, detail=? WHERE run_id=?",
        (
            status,
            to_iso(finished),
            seen,
            created,
            updated,
            error,
            json.dumps(detail, ensure_ascii=False, default=str),
            run_id,
        ),
    )


def _write_catalog_state(
    market_db: Database, *, run_id: str, status: str, updated: datetime, boards: tuple[str, ...]
) -> None:
    total = market_db.scalar("SELECT COUNT(*) FROM instruments") or 0
    payload = {
        "run_id": run_id,
        "status": status,
        "updated_at": to_iso(updated),
        "boards": list(boards),
        "instruments": int(total),
    }
    market_db.execute(
        "INSERT INTO discovery_state(key, value, updated_at) VALUES(?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (CATALOG_STATE_KEY, json.dumps(payload, ensure_ascii=False, default=str), to_iso(updated)),
    )


def read_catalog_state(market_db: Database | None = None) -> dict[str, Any] | None:
    """Last catalog watermark, or ``None`` when discovery never succeeded."""
    db = market_db or get_databases().market
    row = db.query_one("SELECT value, updated_at FROM discovery_state WHERE key=?", (CATALOG_STATE_KEY,))
    if row is None:
        return None
    try:
        payload = json.loads(row["value"])
    except json.JSONDecodeError:
        payload = {}
    payload.setdefault("updated_at", row["updated_at"])
    return payload


def catalog_updated_at(market_db: Database | None = None) -> datetime | None:
    """Best-effort timestamp of the last successful catalog refresh."""
    db = market_db or get_databases().market
    state = read_catalog_state(db)
    if state:
        parsed = _parse_iso(state.get("updated_at"))
        if parsed is not None:
            return parsed
    row = db.query_one(
        "SELECT finished_at FROM discovery_runs WHERE status IN ('complete','partial')"
        " AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1"
    )
    return _parse_iso(row["finished_at"]) if row is not None else None


def _parse_iso(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _raw_payload(row: dict[str, Any]) -> dict[str, Any]:
    """Full source row, so a later revision can be audited field by field."""
    payload = {key: row[key] for key in _KNOWN_COLUMNS if row.get(key) is not None}
    payload["_source"] = "moex-iss/securities"
    return payload


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _int(value: Any, *, default: int) -> int:
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _fe(field: str, message: str, code: str = "invalid") -> FieldError:
    """Build one ``FieldError`` (keeps validation blocks readable)."""
    return FieldError(field=field, message=message, code=code)
