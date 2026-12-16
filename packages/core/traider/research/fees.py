"""One fee profile shared by the screener, training, RL, simulation and paper.

The audit found four independent ways to state a cost (``commission_bps`` in
preflight, a preset-owned value inside the screener, ``fee_bps`` in the risk
module, and a client-supplied ``fee`` on the manual route). They disagreed, so
"the same trade costs the same" was not true. This module is the single parser
and the single arithmetic:

* **two sides are independent** — a buy rate and a sell rate may differ; the
  legacy symmetric ``commission_bps`` still means "both sides equal it";
* **explicit zero is a value** — ``0`` survives, only an *absent* field falls
  back to a default (``value or default`` used to turn 0 into 5 bps);
* **mixed payloads are an error** — sending ``commission_bps`` together with
  ``buy_bps``/``sell_bps`` is a 422, never a silent precedence rule;
* **per-fill rounding** — every charge is quantised to a kopeck, half up, on the
  fill's own notional, so a partially filled order is not overcharged;
* **unknown stays unknown** — an unconfirmed exchange fee or subscription is
  reported as ``excluded_unconfirmed`` instead of being assumed zero.

The arithmetic mirrors ``Traider_Pro_Agent_Kit/fee_reference.py``: the price is
a pre-slippage reference and slippage is a separate debit, never baked into the
execution price.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal

from ..errors import ValidationError

Side = Literal["buy", "sell"]

CENT = Decimal("0.01")
MAX_BPS = Decimal("10000")

FEE_PROFILE_IMPL_VERSION = "1"

#: Default of the legacy symmetric field, kept for old payloads only.
DEFAULT_COMMISSION_BPS = 5.0
DEFAULT_SLIPPAGE_BPS = 2.0


def _decimal(value: Any, *, field_name: str) -> Decimal:
    """Parse a finite non-negative decimal from a string, int or Decimal."""
    if isinstance(value, bool):
        raise ValidationError(
            f"{field_name}: ожидается десятичное число",
            code="invalid_fee",
            field_errors=[{"field": field_name, "message": "bool is not a rate", "code": "invalid"}],
        )
    if isinstance(value, float):
        # Floats are accepted only where a stored profile already used them;
        # the conversion is explicit so 0.03 cannot become 0.030000000000000004.
        value = repr(value)
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(
            f"{field_name}: ожидается десятичное число",
            code="invalid_fee",
            field_errors=[{"field": field_name, "message": "not a decimal", "code": "invalid"}],
        ) from exc
    if not number.is_finite() or number < 0 or number > MAX_BPS:
        raise ValidationError(
            f"{field_name}: допустимо от 0 до 10000 б.п.",
            code="invalid_fee",
            field_errors=[{"field": field_name, "message": "0..10000 bps", "code": "out_of_range"}],
        )
    return number


def _amount(value: Any, *, field_name: str) -> Decimal:
    """Parse a finite non-negative money amount (RUB), not a rate."""
    if isinstance(value, bool):
        raise ValidationError(
            f"{field_name}: ожидается сумма",
            code="invalid_amount",
            field_errors=[{"field": field_name, "message": "bool is not an amount", "code": "invalid"}],
        )
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(
            f"{field_name}: ожидается сумма",
            code="invalid_amount",
            field_errors=[{"field": field_name, "message": "not a decimal", "code": "invalid"}],
        ) from exc
    if not number.is_finite() or number < 0:
        raise ValidationError(
            f"{field_name}: ожидается неотрицательная сумма",
            code="invalid_amount",
            field_errors=[{"field": field_name, "message": ">= 0", "code": "invalid"}],
        )
    return number


def money(value: Decimal) -> Decimal:
    """Kopeck rounding, half up (accounting, not banker's)."""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class FeeProfile:
    """A cost scenario: two broker rates, two slippage rates, fixed charges.

    ``status="assumption"`` means the scenario is *not* a confirmed tariff; the
    UI must label it "Сценарий" and the paper account must ask for review before
    using it.
    """

    buy_bps: Decimal = Decimal(str(DEFAULT_COMMISSION_BPS))
    sell_bps: Decimal = Decimal(str(DEFAULT_COMMISSION_BPS))
    slippage_buy_bps: Decimal = Decimal(str(DEFAULT_SLIPPAGE_BPS))
    slippage_sell_bps: Decimal = Decimal(str(DEFAULT_SLIPPAGE_BPS))
    exchange_buy_bps: Decimal | None = None
    exchange_sell_bps: Decimal | None = None
    monthly_rub: Decimal | None = None
    currency: str = "RUB"
    rounding: str = "per_fill_half_up_to_kopeck"
    status: str = "assumption"
    profile_id: str = "default_symmetric"
    version: int = 1
    label: str = "Симметричные ставки"
    source: str = "legacy commission_bps"
    assumptions: tuple[str, ...] = field(default_factory=tuple)

    # -- arithmetic --------------------------------------------------------
    def rate(self, side: Side, kind: str = "commission") -> Decimal:
        """Fraction of notional charged for one side (bps / 10 000)."""
        if kind == "slippage":
            raw = self.slippage_buy_bps if side == "buy" else self.slippage_sell_bps
        elif kind == "exchange":
            raw = self.exchange_buy_bps if side == "buy" else self.exchange_sell_bps
            if raw is None:
                return Decimal(0)
        else:
            raw = self.buy_bps if side == "buy" else self.sell_bps
        return raw / MAX_BPS

    @property
    def round_trip_cost(self) -> float:
        """Fraction of notional lost to costs on an equal-size round trip."""
        total = Decimal(0)
        for side in ("buy", "sell"):
            total += self.rate(side) + self.rate(side, "slippage") + self.rate(side, "exchange")
        return float(total)

    def quote(self, side: Side, price: Any, quantity: int, *, partial: bool = False) -> dict[str, Any]:
        """Price one fill exactly as the engine will book it."""
        if side not in ("buy", "sell"):
            raise ValidationError(
                f"сторона {side!r} не поддерживается",
                code="invalid_side",
                field_errors=[{"field": "side", "message": "buy|sell", "code": "invalid"}],
            )
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise ValidationError(
                "количество должно быть целым положительным",
                code="invalid_quantity",
                field_errors=[{"field": "quantity", "message": "> 0", "code": "invalid"}],
            )
        reference = _amount(price, field_name="price")
        if reference <= 0:
            raise ValidationError(
                "цена должна быть положительной",
                code="invalid_price",
                field_errors=[{"field": "price", "message": "> 0", "code": "invalid"}],
            )
        notional = money(reference * quantity)
        if notional <= 0:
            raise ValidationError(
                "оборот меньше копейки",
                code="notional_too_small",
                field_errors=[{"field": "price", "message": "notional < 0.01", "code": "invalid"}],
            )
        broker = money(notional * self.rate(side))
        exchange = money(notional * self.rate(side, "exchange"))
        slippage = money(notional * self.rate(side, "slippage"))
        costs = broker + exchange + slippage
        excluded: list[str] = []
        if self.exchange_buy_bps is None:
            excluded.append("exchange_buy_bps")
        if self.exchange_sell_bps is None:
            excluded.append("exchange_sell_bps")
        if self.monthly_rub is None:
            excluded.append("monthly_rub")
        if partial and self.monthly_rub is None:
            excluded.append("subscription_per_fill")
        return {
            "side": side,
            "reference_price": format(reference, "f"),
            "quantity": int(quantity),
            "notional": format(notional, "f"),
            "broker": format(broker, "f"),
            "exchange": format(exchange, "f"),
            "slippage": format(slippage, "f"),
            "costs": format(costs, "f"),
            "cash_delta": format(
                (notional if side == "sell" else -notional) - costs, "f"
            ),
            "costs_bps": format(
                ((costs / notional * MAX_BPS) if notional else Decimal(0)).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                ),
                "f",
            ),
            "excluded_unconfirmed": sorted(set(excluded)),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "version": int(self.version),
            "label": self.label,
            "status": self.status,
            "source": self.source,
            "currency": self.currency,
            "rounding": self.rounding,
            "buy_bps": format(self.buy_bps, "f"),
            "sell_bps": format(self.sell_bps, "f"),
            "slippage_buy_bps": format(self.slippage_buy_bps, "f"),
            "slippage_sell_bps": format(self.slippage_sell_bps, "f"),
            "exchange_buy_bps": None if self.exchange_buy_bps is None else format(self.exchange_buy_bps, "f"),
            "exchange_sell_bps": None if self.exchange_sell_bps is None else format(self.exchange_sell_bps, "f"),
            "monthly_rub": None if self.monthly_rub is None else format(self.monthly_rub, "f"),
            "round_trip_cost": round(self.round_trip_cost, 8),
            "round_trip_bps": round(self.round_trip_cost * 10_000.0, 4),
            "assumptions": list(self.assumptions),
            "is_confirmed_tariff": self.status == "confirmed",
            "impl_version": FEE_PROFILE_IMPL_VERSION,
        }


def symmetric_profile(
    *,
    commission_bps: Any = DEFAULT_COMMISSION_BPS,
    slippage_bps: Any = DEFAULT_SLIPPAGE_BPS,
    source: str = "legacy commission_bps",
) -> FeeProfile:
    """Old single-rate payload, interpreted as both sides equal."""
    buy = _decimal(commission_bps, field_name="commission_bps")
    slip = _decimal(slippage_bps, field_name="slippage_bps")
    return FeeProfile(
        buy_bps=buy,
        sell_bps=buy,
        slippage_buy_bps=slip,
        slippage_sell_bps=slip,
        profile_id="symmetric" if buy != Decimal(str(DEFAULT_COMMISSION_BPS)) else "default_symmetric",
        label="Симметричные ставки",
        source=source,
    )


def profile_from_payload(
    payload: dict[str, Any] | None,
    *,
    default_commission_bps: float = DEFAULT_COMMISSION_BPS,
    default_slippage_bps: float = DEFAULT_SLIPPAGE_BPS,
) -> FeeProfile:
    """Resolve one fee scenario from a request, rejecting mixed styles.

    Rules (spec §4 «Нулевые значения»):

    * ``buy_bps``/``sell_bps`` present → independent rates; a missing side is
      taken as ``0`` **and recorded as an assumption**, never as 5 bps;
    * only ``commission_bps`` present → both sides equal it (legacy);
    * both styles present → 422 ``conflicting_fee_fields``;
    * absent fields → the caller's default, which is the only place a default
      may be applied.
    """
    data = dict(payload or {})
    raw_buy = data.get("buy_bps", data.get("commission_buy_bps"))
    raw_sell = data.get("sell_bps", data.get("commission_sell_bps"))
    raw_combined = data.get("commission_bps")
    has_sides = raw_buy is not None or raw_sell is not None
    if has_sides and raw_combined is not None:
        raise ValidationError(
            "нельзя одновременно задавать commission_bps и buy_bps/sell_bps",
            code="conflicting_fee_fields",
            status_code=422,
            field_errors=[
                {
                    "field": "commission_bps",
                    "message": "укажите ставки сторон или комиссию, но не обе формы",
                    "code": "conflict",
                }
            ],
            details={"commission_bps": raw_combined, "buy_bps": raw_buy, "sell_bps": raw_sell},
        )

    assumptions: list[str] = []
    if has_sides:
        if raw_buy is None:
            assumptions.append("Ставка покупки не указана: принят 0 б.п. как допущение")
            raw_buy = "0"
        if raw_sell is None:
            assumptions.append("Ставка продажи не указана: принят 0 б.п. как допущение")
            raw_sell = "0"
        buy = _decimal(raw_buy, field_name="buy_bps")
        sell = _decimal(raw_sell, field_name="sell_bps")
        source = "user"
        status = str(data.get("fee_status") or "assumption")
    else:
        combined = (
            raw_combined if raw_combined is not None else default_commission_bps
        )
        buy = sell = _decimal(combined, field_name="commission_bps")
        source = "legacy commission_bps" if raw_combined is not None else "default"
        status = "assumption"

    raw_slip_buy = data.get("slippage_buy_bps", data.get("slippage_bps"))
    raw_slip_sell = data.get("slippage_sell_bps", data.get("slippage_bps"))
    slip_buy = _decimal(
        raw_slip_buy if raw_slip_buy is not None else default_slippage_bps,
        field_name="slippage_buy_bps",
    )
    slip_sell = _decimal(
        raw_slip_sell if raw_slip_sell is not None else default_slippage_bps,
        field_name="slippage_sell_bps",
    )
    exchange_buy = data.get("exchange_buy_bps")
    exchange_sell = data.get("exchange_sell_bps")
    monthly = data.get("monthly_rub")
    return FeeProfile(
        buy_bps=buy,
        sell_bps=sell,
        slippage_buy_bps=slip_buy,
        slippage_sell_bps=slip_sell,
        exchange_buy_bps=(
            None if exchange_buy is None else _decimal(exchange_buy, field_name="exchange_buy_bps")
        ),
        exchange_sell_bps=(
            None if exchange_sell is None else _decimal(exchange_sell, field_name="exchange_sell_bps")
        ),
        monthly_rub=None if monthly is None else _decimal(monthly, field_name="monthly_rub"),
        profile_id=str(data.get("fee_profile_id") or ("user_scenario" if has_sides else "symmetric")),
        version=int(data.get("fee_profile_version") or 1),
        label=str(data.get("fee_profile_label") or "Ставки покупки и продажи"),
        status=status,
        source=source,
        assumptions=tuple(assumptions),
    )


def profile_from_spec(spec: dict[str, Any]) -> FeeProfile:
    """Build a profile from ``spec/research_presets.v1.json``'s ``fee_profile``."""
    payload = dict(spec or {})
    return FeeProfile(
        buy_bps=_decimal(payload.get("buy_bps", "0"), field_name="buy_bps"),
        sell_bps=_decimal(payload.get("sell_bps", "0"), field_name="sell_bps"),
        slippage_buy_bps=_decimal(
            payload.get("slippage_buy_bps", "2"), field_name="slippage_buy_bps"
        ),
        slippage_sell_bps=_decimal(
            payload.get("slippage_sell_bps", "2"), field_name="slippage_sell_bps"
        ),
        exchange_buy_bps=(
            None
            if payload.get("exchange_buy_bps") is None
            else _decimal(payload["exchange_buy_bps"], field_name="exchange_buy_bps")
        ),
        exchange_sell_bps=(
            None
            if payload.get("exchange_sell_bps") is None
            else _decimal(payload["exchange_sell_bps"], field_name="exchange_sell_bps")
        ),
        monthly_rub=(
            None
            if payload.get("monthly_rub") is None
            else _decimal(payload["monthly_rub"], field_name="monthly_rub")
        ),
        currency=str(payload.get("currency") or "RUB"),
        rounding=str(payload.get("rounding") or "per_fill_half_up_to_kopeck"),
        status=str(payload.get("status") or "assumption"),
        profile_id=str(payload.get("profile_id") or payload.get("id") or "custom"),
        version=int(payload.get("version") or 1),
        label=str(payload.get("label") or "Пользовательский сценарий"),
        source=str(payload.get("sell_source") or "user"),
    )


def preview(
    profile: FeeProfile,
    *,
    buy_notional: Any = "100000",
    sell_notional: Any = "100000",
    price: Any = "100",
) -> dict[str, Any]:
    """Cost of one entry and one exit at the given notionals, per-fill exact."""
    reference = _amount(price, field_name="price")
    if reference <= 0:
        raise ValidationError(
            "цена должна быть положительной",
            code="invalid_price",
            field_errors=[{"field": "price", "message": "> 0", "code": "invalid"}],
        )
    legs: list[dict[str, Any]] = []
    for side, raw in (("buy", buy_notional), ("sell", sell_notional)):
        notional = _amount(raw, field_name=f"{side}_notional")
        quantity = int(notional / reference)
        if quantity <= 0:
            raise ValidationError(
                f"{side}_notional меньше одной акции по цене {format(reference, 'f')}",
                code="notional_too_small",
                field_errors=[
                    {"field": f"{side}_notional", "message": "too small", "code": "invalid"}
                ],
            )
        legs.append(profile.quote(side, reference, quantity))
    total_costs = sum(Decimal(leg["costs"]) for leg in legs)
    turnover = sum(Decimal(leg["notional"]) for leg in legs)
    per_month = None
    if profile.monthly_rub is not None:
        per_month = format(profile.monthly_rub, "f")
    return {
        "profile": profile.to_dict(),
        "legs": legs,
        "total_costs": format(total_costs, "f"),
        "total_turnover": format(turnover, "f"),
        "costs_bps_of_turnover": format(
            ((total_costs / turnover * MAX_BPS) if turnover else Decimal(0)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            ),
            "f",
        ),
        "monthly_rub": per_month,
        "cash_change": format(
            sum(Decimal(leg["cash_delta"]) for leg in legs), "f"
        ),
        "excluded_unconfirmed": sorted(
            {item for leg in legs for item in leg["excluded_unconfirmed"]}
        ),
        "scenario_only": profile.status != "confirmed",
        "note": (
            "Сценарий, а не подтверждённый тариф БКС: ставки заданы вручную и "
            "требуют сверки с договором"
            if profile.status != "confirmed"
            else "Профиль подтверждён"
        ),
    }


__all__ = [
    "CENT",
    "DEFAULT_COMMISSION_BPS",
    "DEFAULT_SLIPPAGE_BPS",
    "FEE_PROFILE_IMPL_VERSION",
    "FeeProfile",
    "MAX_BPS",
    "Side",
    "money",
    "preview",
    "profile_from_payload",
    "profile_from_spec",
    "symmetric_profile",
]
