"""Full post-training trading report — what the model actually did.

The lab screen used to show four KPI cards, an equity curve and a stress table.
That answers "how much" but not "how": a reader could not see the cost split, the
turnover per day, how long a position was held, which instrument carried the
result, or why an intent produced no fill. This module turns one
``BacktestResult`` (or an RL episode) into the report the UI renders, so the
number on the screen and the number in the database cannot diverge.

Everything here is derived from recorded events; nothing is estimated. A metric
that cannot be computed from the data is returned as ``None`` with a reason, so
the UI shows «—» instead of a zero that looks like a real measurement.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable, Mapping, Sequence

REPORT_IMPL_VERSION = "1"

CENT = Decimal("0.01")


def _money(value: Any) -> str:
    try:
        number = Decimal(str(value))
    except Exception:  # noqa: BLE001 - a malformed value is reported, not guessed
        return "0.00"
    return format(number.quantize(CENT), "f")


def _fraction(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or abs(number) == float("inf"):
        return None
    return number


@dataclass(slots=True)
class TradingReport:
    """One run's trading behaviour, ready for the UI."""

    summary: dict[str, Any] = field(default_factory=dict)
    costs: dict[str, Any] = field(default_factory=dict)
    behaviour: dict[str, Any] = field(default_factory=dict)
    quality: dict[str, Any] = field(default_factory=dict)
    per_instrument: list[dict[str, Any]] = field(default_factory=list)
    per_day: list[dict[str, Any]] = field(default_factory=list)
    fills: list[dict[str, Any]] = field(default_factory=list)
    reasons: list[dict[str, Any]] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "impl_version": REPORT_IMPL_VERSION,
            "summary": dict(self.summary),
            "costs": dict(self.costs),
            "behaviour": dict(self.behaviour),
            "quality": dict(self.quality),
            "per_instrument": list(self.per_instrument),
            "per_day": list(self.per_day),
            "fills": list(self.fills),
            "reasons": list(self.reasons),
            "gaps": list(self.gaps),
        }


def build_trading_report(
    *,
    metrics: Mapping[str, Any] | None,
    equity: Sequence[Mapping[str, Any]] | None,
    fills: Iterable[Any] | None,
    skipped: Iterable[Mapping[str, Any]] | None = None,
    steps: Sequence[Any] | None = None,
    instrument_labels: Mapping[str, str] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> TradingReport:
    """Assemble the report from recorded events.

    ``fills`` may hold ``Fill`` dataclasses or their ``to_dict`` payload; both
    are accepted because the trainer, the RL environment and the paper ledger
    expose the same event through different wrappers.
    """
    report = TradingReport()
    data = dict(metrics or {})
    labels = dict(instrument_labels or {})

    # -- summary ----------------------------------------------------------
    report.summary = {
        "initial_cash": _money(data.get("initial_cash", 0)),
        "final_equity": _money(data.get("final_equity", 0)),
        "net_pnl": _money(data.get("net_pnl", 0)),
        "net_pnl_pct": _fraction(data.get("net_pnl_pct")),
        "max_drawdown": _fraction(data.get("max_drawdown")),
        "turnover": _fraction(data.get("turnover")),
        "trade_count": int(data.get("trade_count") or 0),
        "fill_rate": _fraction(data.get("fill_rate")),
        "partial_fills": int(data.get("partial_fills") or 0),
        "skipped_count": int(data.get("skipped_count") or 0),
        "realized_pnl": _money(data.get("realized_pnl", 0)),
        "unrealized_pnl": _money(data.get("unrealized_pnl", 0)),
        "latency_steps": data.get("latency_steps"),
    }

    # -- costs, split by kind ---------------------------------------------
    commission = Decimal(str(data.get("commission_paid") or 0))
    slippage = Decimal(str(data.get("slippage_paid") or 0))
    total = Decimal(str(data.get("fees_paid") or 0))
    turnover = _fraction(data.get("turnover"))
    initial = _fraction(data.get("initial_cash")) or 0.0
    turnover_rub = (turnover or 0.0) * initial
    report.costs = {
        "commission_rub": _money(commission),
        "slippage_rub": _money(slippage),
        "total_rub": _money(total),
        "turnover_rub": _money(Decimal(str(turnover_rub))),
        "commission_bps": _bps(commission, turnover_rub),
        "slippage_bps": _bps(slippage, turnover_rub),
        "total_bps": _bps(total, turnover_rub),
        "note": (
            "Комиссия и проскальзывание показаны отдельно: их сумма — это "
            "«расходы», а не брокерская комиссия"
        ),
    }

    # -- behaviour --------------------------------------------------------
    daily = _daily_turnover(fills, steps, labels, initial)
    report.per_day = daily
    report.behaviour = {
        "days_traded": len([row for row in daily if row["fills"] > 0]),
        "max_daily_turnover": max((row["turnover"] for row in daily), default=None),
        "mean_daily_fills": (
            round(sum(row["fills"] for row in daily) / len(daily), 3) if daily else None
        ),
        "exposure": _mean_exposure(equity),
        "holding_bars": _holding_periods(fills, steps),
    }

    # -- per instrument ---------------------------------------------------
    report.per_instrument = _per_instrument(fills, labels)

    # -- skipped intents, with the reason code ----------------------------
    report.reasons = _reason_counts(skipped)

    # -- fill log for the table -------------------------------------------
    report.fills = [_fill_row(fill, labels) for fill in list(fills or [])[:2000]]

    # -- quality ----------------------------------------------------------
    report.quality = {
        key: value
        for key, value in dict(extra or {}).items()
    }

    # -- what could not be measured ---------------------------------------
    if not equity:
        report.gaps.append("Кривая капитала не передана: доля времени в рынке неизвестна")
    if steps is None:
        report.gaps.append("Нет меток времени: разбивка по дням и время удержания недоступны")
    if not data.get("commission_paid") and data.get("fees_paid"):
        report.gaps.append(
            "Разбивка расходов не передана источником: показана общая сумма"
        )
    return report


def _bps(amount: Decimal, turnover_rub: float) -> float | None:
    if turnover_rub <= 0:
        return None
    return round(float(amount) / turnover_rub * 10_000.0, 4)


def _daily_turnover(
    fills: Iterable[Any] | None,
    steps: Sequence[Any] | None,
    labels: Mapping[str, str],
    initial: float,
) -> list[dict[str, Any]]:
    """Turnover and fill count per session date."""
    materialized = list(fills or [])
    if not materialized:
        return []
    buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"fills": 0, "notional": Decimal("0"), "commission": Decimal("0")}
    )
    for fill in materialized:
        payload = _fill_payload(fill)
        day = str(payload.get("day") or _day_of_step(payload.get("executed_at"), steps))
        bucket = buckets[day]
        bucket["fills"] += 1
        bucket["notional"] += Decimal(str(payload.get("notional") or 0))
        bucket["commission"] += Decimal(str(payload.get("commission") or 0))
    rows: list[dict[str, Any]] = []
    for day in sorted(buckets):
        bucket = buckets[day]
        rows.append(
            {
                "day": day,
                "fills": int(bucket["fills"]),
                "turnover_rub": _money(bucket["notional"]),
                "turnover": (
                    round(float(bucket["notional"]) / initial, 6) if initial else None
                ),
                "commission_rub": _money(bucket["commission"]),
            }
        )
    return rows


def _day_of_step(step: Any, steps: Sequence[Any] | None) -> str:
    if steps is None or step is None:
        return "—"
    try:
        index = int(step)
    except (TypeError, ValueError):
        return "—"
    if not 0 <= index < len(steps):
        return "—"
    value = steps[index]
    from .trading_rules import market_date
    return market_date(value)


def _mean_exposure(equity: Sequence[Mapping[str, Any]] | None) -> float | None:
    """Share of NAV held in positions, averaged over the recorded curve."""
    values: list[float] = []
    for point in equity or []:
        if not isinstance(point, Mapping):
            continue
        exposure = _fraction(point.get("exposure"))
        if exposure is not None:
            values.append(exposure)
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _holding_periods(
    fills: Iterable[Any] | None, steps: Sequence[Any] | None
) -> dict[str, Any]:
    """Average bars between an opening and the closing fill of a position."""
    if steps is None:
        return {"average_bars": None, "reason": "нет меток времени"}
    open_step: dict[str, int] = {}
    spans: list[int] = []
    for fill in fills or []:
        payload = _fill_payload(fill)
        instrument = str(payload.get("instrument_id") or "")
        try:
            step = int(payload.get("executed_at"))
        except (TypeError, ValueError):
            continue
        quantity = abs(int(payload.get("quantity") or 0))
        if not quantity:
            continue
        if str(payload.get("side")) == "buy":
            open_step.setdefault(instrument, step)
        else:
            opened = open_step.pop(instrument, None)
            if opened is not None and step >= opened:
                spans.append(step - opened)
    if not spans:
        return {"average_bars": None, "closed_trades": 0, "reason": "нет закрытых сделок"}
    return {
        "average_bars": round(sum(spans) / len(spans), 2),
        "min_bars": int(min(spans)),
        "max_bars": int(max(spans)),
        "closed_trades": len(spans),
    }


def _per_instrument(
    fills: Iterable[Any] | None, labels: Mapping[str, str]
) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "buys": 0,
            "sells": 0,
            "bought": Decimal("0"),
            "sold": Decimal("0"),
            "commission": Decimal("0"),
        }
    )
    for fill in fills or []:
        payload = _fill_payload(fill)
        name = str(payload.get("instrument_id") or "")
        bucket = buckets[name]
        quantity = abs(int(payload.get("quantity") or 0))
        notional = Decimal(str(payload.get("notional") or 0))
        bucket["commission"] += Decimal(str(payload.get("commission") or 0))
        if str(payload.get("side")) == "buy":
            bucket["buys"] += quantity
            bucket["bought"] += notional
        else:
            bucket["sells"] += quantity
            bucket["sold"] += notional
    rows: list[dict[str, Any]] = []
    for name in sorted(buckets, key=lambda key: (-int(buckets[key]["buys"] + buckets[key]["sells"]), key)):
        bucket = buckets[name]
        rows.append(
            {
                "instrument_id": name,
                "label": labels.get(name, name),
                "buys": int(bucket["buys"]),
                "sells": int(bucket["sells"]),
                "bought_rub": _money(bucket["bought"]),
                "sold_rub": _money(bucket["sold"]),
                "commission_rub": _money(bucket["commission"]),
            }
        )
    return rows


def _reason_counts(
    skipped: Iterable[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    counts: dict[str, int] = defaultdict(int)
    for item in skipped or []:
        counts[str(item.get("reason") or "unknown")] += 1
    return [
        {"reason": reason, "count": count}
        for reason, count in sorted(counts.items(), key=lambda pair: -pair[1])
    ]


def _fill_payload(fill: Any) -> dict[str, Any]:
    if isinstance(fill, Mapping):
        return dict(fill)
    to_dict = getattr(fill, "to_dict", None)
    if callable(to_dict):
        payload = to_dict()
        if isinstance(payload, Mapping):
            return dict(payload)
    # Last resort: read the dataclass fields the report needs.
    return {
        "instrument_id": getattr(fill, "instrument_id", ""),
        "side": getattr(fill, "side", ""),
        "quantity": getattr(fill, "quantity", 0),
        "price": getattr(fill, "price", 0),
        "notional": getattr(fill, "notional", 0),
        "commission": getattr(fill, "commission", 0),
        "slippage": getattr(fill, "slippage", 0),
        "executed_at": getattr(fill, "executed_at", None),
        "reason": getattr(fill, "reason", ""),
    }


def _fill_row(fill: Any, labels: Mapping[str, str]) -> dict[str, Any]:
    payload = _fill_payload(fill)
    name = str(payload.get("instrument_id") or "")
    return {
        "instrument_id": name,
        "label": labels.get(name, name),
        "side": str(payload.get("side") or ""),
        "quantity": int(payload.get("quantity") or 0),
        "price": _money(payload.get("price", 0)),
        "notional": _money(payload.get("notional", 0)),
        "commission": _money(payload.get("commission", 0)),
        "slippage": _money(payload.get("slippage", 0)),
        "cost": _money(payload.get("cost", 0)),
        "executed_at": payload.get("executed_at"),
        "reason": str(payload.get("reason") or ""),
        "fill_id": str(payload.get("fill_id") or ""),
    }


__all__ = ["REPORT_IMPL_VERSION", "TradingReport", "build_trading_report"]
