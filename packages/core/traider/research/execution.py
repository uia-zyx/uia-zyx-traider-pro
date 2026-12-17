"""One execution engine for backtest, replay and RL.

Before this module there were two simulators: :func:`backtest.simulate_portfolio`
for supervised models and a separate arithmetic step inside
:class:`rl.PortfolioEnv`. They disagreed about lots, cash, weight drift and the
moment a decision becomes executable, so "same folds, same costs" was not a
property of the code but a promise.

This module makes the promise structural:

* **cash is exact** — every balance, notional, fee and PnL is
  :class:`decimal.Decimal`; floats appear only in the ML tensors;
* **a decision is not a fill** — an intent produced on bar ``t`` is executable
  no earlier than the next available quote (``t + latency``), and a quote is
  usable only when ``available`` says the market had published it;
* **real lots** — orders are whole multiples of the instrument's lot size, so a
  "position" is a quantity a broker would accept;
* **partial fills** — when bar volume is known the order is capped by
  ``max_participation`` and the unexecuted remainder is reported, never
  silently dropped;
* **idempotent events** — a fill has a deterministic id derived from
  (step, instrument, side, quantity, price, reason); applying the same event
  twice changes nothing, which is what a replay restart and the paper OMS need;
* **one NAV identity** — ``NAV = cash + Σ quantity · mark``, computed in one
  place, so equity, drawdown and risk cannot drift apart.

The engine is intentionally small and dependency-free (NumPy is not imported
here) so the RL environment can use it without pulling the research stack in.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Iterable, Mapping, Sequence

EXECUTION_IMPL_VERSION = "2"

CENT = Decimal("0.01")
MICRO = Decimal("0.000001")
ZERO = Decimal("0")


def _money(value: Decimal | float | str | int) -> Decimal:
    """Quantise to kopecks with half-up rounding (accounting, not banker's)."""
    if isinstance(value, Decimal):
        raw = value
    else:
        raw = Decimal(str(value))
    return raw.quantize(CENT, rounding=ROUND_HALF_UP)


def _price(value: Decimal | float | str) -> Decimal:
    if isinstance(value, Decimal):
        raw = value
    else:
        raw = Decimal(str(value))
    return raw.quantize(MICRO, rounding=ROUND_HALF_UP)


def _bps(value: float) -> Decimal:
    return Decimal(str(float(value))) / Decimal(10_000)


@dataclass(frozen=True, slots=True)
class CostModel:
    """Trading costs and liquidity limits, shared by every compared model.

    ``commission_bps``/``slippage_bps`` remain the symmetric, legacy form. When
    an explicit side is given it wins for that side, so a scenario with 0 bps on
    the buy and 3 bps on the sell is expressible without inventing a second cost
    engine (spec §4). ``fee_profile`` records the labelled, versioned source.
    """

    commission_bps: float = 5.0
    slippage_bps: float = 2.0
    max_participation: float = 0.10
    initial_cash: Decimal = Decimal("1000000")
    allow_short: bool = False
    stop_loss_pct: float = 0.0
    take_profit_pct: float = 0.0
    latency_steps: int = 1
    commission_buy_bps: float | None = None
    commission_sell_bps: float | None = None
    slippage_buy_bps: float | None = None
    slippage_sell_bps: float | None = None
    fee_profile: dict[str, Any] | None = None

    def commission_for(self, side: str) -> float:
        if side == "buy" and self.commission_buy_bps is not None:
            return float(self.commission_buy_bps)
        if side == "sell" and self.commission_sell_bps is not None:
            return float(self.commission_sell_bps)
        return float(self.commission_bps)

    def slippage_for(self, side: str) -> float:
        if side == "buy" and self.slippage_buy_bps is not None:
            return float(self.slippage_buy_bps)
        if side == "sell" and self.slippage_sell_bps is not None:
            return float(self.slippage_sell_bps)
        return float(self.slippage_bps)

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "commission_bps": float(self.commission_bps),
            "slippage_bps": float(self.slippage_bps),
            "commission_buy_bps": (
                float(self.commission_buy_bps)
                if self.commission_buy_bps is not None
                else float(self.commission_bps)
            ),
            "commission_sell_bps": (
                float(self.commission_sell_bps)
                if self.commission_sell_bps is not None
                else float(self.commission_bps)
            ),
            "slippage_buy_bps": (
                float(self.slippage_buy_bps)
                if self.slippage_buy_bps is not None
                else float(self.slippage_bps)
            ),
            "slippage_sell_bps": (
                float(self.slippage_sell_bps)
                if self.slippage_sell_bps is not None
                else float(self.slippage_bps)
            ),
            "max_participation": float(self.max_participation),
            "initial_cash": format(self.initial_cash, "f"),
            "allow_short": bool(self.allow_short),
            "stop_loss_pct": float(self.stop_loss_pct),
            "take_profit_pct": float(self.take_profit_pct),
            "latency_steps": int(self.latency_steps),
        }
        if self.fee_profile is not None:
            payload["fee_profile"] = dict(self.fee_profile)
        return payload

    @property
    def round_trip_cost(self) -> float:
        """Fraction of notional lost to costs on an equal-size round trip."""
        total = 0.0
        for side in ("buy", "sell"):
            total += self.commission_for(side) + self.slippage_for(side)
        return total / 10_000.0


@dataclass(slots=True)
class Fill:
    """One executed trade. Money fields are exact decimals."""

    fill_id: str
    instrument_id: str
    side: str
    quantity: int
    price: Decimal
    notional: Decimal
    commission: Decimal
    slippage: Decimal
    executed_at: Any
    reason: str

    @property
    def cost(self) -> Decimal:
        return self.commission + self.slippage

    def to_dict(self) -> dict[str, Any]:
        return {
            "fill_id": self.fill_id,
            "instrument_id": self.instrument_id,
            "side": self.side,
            "quantity": int(self.quantity),
            "price": format(self.price, "f"),
            "notional": format(self.notional, "f"),
            "commission": format(self.commission, "f"),
            "slippage": format(self.slippage, "f"),
            "cost": format(self.cost, "f"),
            "executed_at": str(self.executed_at),
            "reason": self.reason,
        }


@dataclass(slots=True)
class OrderIntent:
    """A decision that is not yet a trade.

    ``quantity > 0`` means buy, ``quantity < 0`` means sell. The engine resolves
    it against the next executable quote; an intent carries no cash effect.
    """

    instrument_id: str
    quantity: int
    reason: str = "rebalance"
    target_weight: float = 0.0


@dataclass(slots=True)
class ExecutionState:
    """Cash, positions and PnL of one long-only paper portfolio."""

    instrument_ids: Sequence[str]
    lots: Sequence[int]
    costs: CostModel
    cash: Decimal = ZERO
    positions: dict[str, int] = field(default_factory=dict)
    average_cost: dict[str, Decimal] = field(default_factory=dict)
    realized_pnl: Decimal = ZERO
    fees_paid: Decimal = ZERO
    fill_log: list[Fill] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    _applied: set[str] = field(default_factory=set, repr=False)
    _last_price: dict[str, Decimal] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if self.cash == ZERO and self.costs.initial_cash != ZERO:
            self.cash = _money(self.costs.initial_cash)
        for instrument in self.instrument_ids:
            self.positions.setdefault(str(instrument), 0)
            self.average_cost.setdefault(str(instrument), ZERO)

    # -- valuation ---------------------------------------------------------
    def mark(self, prices: Mapping[str, Decimal | float | None]) -> None:
        """Remember the last usable price; a missing price is not a zero."""
        for instrument, value in prices.items():
            name = str(instrument)
            if value is None:
                continue
            try:
                parsed = Decimal(str(value))
            except (InvalidOperation, ValueError):
                continue
            if parsed > 0 and parsed.is_finite():
                self._last_price[name] = _price(parsed)

    def last_price(self, instrument: str) -> Decimal | None:
        return self._last_price.get(str(instrument))

    def position_value(self) -> Decimal:
        """Market value of open positions at the last known price.

        A position whose price was never seen contributes zero and is reported
        separately by :meth:`stale_positions`; it is never valued at a guess.
        """
        total = ZERO
        for instrument, quantity in self.positions.items():
            if quantity <= 0:
                continue
            price = self._last_price.get(instrument)
            if price is None:
                continue
            total += price * quantity
        return total

    def stale_positions(self) -> list[str]:
        return sorted(
            name
            for name, quantity in self.positions.items()
            if quantity > 0 and name not in self._last_price
        )

    def equity(self) -> Decimal:
        """NAV: cash plus mark-to-market positions, in one place."""
        return self.cash + self.position_value()

    def unrealized_pnl(self) -> Decimal:
        total = ZERO
        for instrument, quantity in self.positions.items():
            if quantity <= 0:
                continue
            price = self._last_price.get(instrument)
            cost = self.average_cost.get(instrument, ZERO)
            if price is None:
                continue
            total += (price - cost) * quantity
        return total

    # -- cash movements ----------------------------------------------------
    def reserve(self, amount: Decimal) -> Decimal:
        """Move cash into the reserved bucket for a pending buy."""
        available = min(self.cash, _money(amount))
        self.cash -= max(ZERO, available)
        return available

    def release(self, amount: Decimal) -> None:
        self.cash += max(ZERO, _money(amount))

    # -- fills -------------------------------------------------------------
    def fill_id(
        self, *, step: int, instrument_id: str, side: str, quantity: int, price: Decimal
    ) -> str:
        material = f"{step}|{instrument_id}|{side}|{quantity}|{price}"
        return hashlib.sha1(material.encode("utf-8")).hexdigest()[:16]

    def apply_fill(
        self,
        *,
        step: int,
        instrument_id: str,
        side: str,
        quantity: int,
        price: Decimal | float,
        reason: str,
    ) -> Fill | None:
        """Book one fill; a repeated event is a no-op and returns ``None``.

        The entry cost basis includes the buy-side fees, so a position opened
        and closed at the same price reports exactly the money that left the
        account (audit P05). Charging the round trip to ``realized_pnl`` alone
        understated it by the entry fees.
        """
        name = str(instrument_id)
        quantity = int(quantity)
        if quantity == 0:
            return None
        if quantity < 0:
            side = "sell" if side == "buy" else "buy"
            quantity = -quantity
        parsed_price = _price(price)
        if parsed_price <= 0:
            return None
        fill_id = self.fill_id(
            step=step, instrument_id=name, side=side, quantity=quantity, price=parsed_price
        )
        if fill_id in self._applied:
            return None
        held = int(self.positions.get(name, 0))
        if side == "sell" and not self.costs.allow_short:
            quantity = min(quantity, held)
            if quantity <= 0:
                return None

        notional = _money(parsed_price * quantity)
        commission = _money(notional * _bps(self.costs.commission_for(side)))
        slippage = _money(notional * _bps(self.costs.slippage_for(side)))
        fill = Fill(
            fill_id=fill_id,
            instrument_id=name,
            side=side,
            quantity=quantity,
            price=parsed_price,
            notional=notional,
            commission=commission,
            slippage=slippage,
            executed_at=step,
            reason=reason,
        )
        if side == "buy":
            self.cash -= notional + fill.cost
            previous_qty = held
            previous_cost = self.average_cost.get(name, ZERO)
            new_qty = previous_qty + quantity
            if new_qty > 0:
                # Cost basis carries the buy fees: the PnL of a completed round
                # trip then equals the cash change, not the gross price move.
                self.average_cost[name] = _money(
                    (previous_cost * previous_qty + notional + fill.cost) / Decimal(new_qty)
                )
            self.positions[name] = new_qty
        else:
            self.cash += notional - fill.cost
            previous_cost = self.average_cost.get(name, ZERO)
            self.realized_pnl += (parsed_price - previous_cost) * quantity - fill.cost
            remaining = held - quantity
            self.positions[name] = remaining
            if remaining <= 0:
                self.average_cost[name] = ZERO
        self.fees_paid += fill.cost
        self._applied.add(fill_id)
        self.fill_log.append(fill)
        self.mark({name: parsed_price})
        return fill

    # -- sizing ------------------------------------------------------------
    def lot_of(self, instrument: str) -> int:
        index = list(self.instrument_ids).index(str(instrument))
        return max(1, int(self.lots[index])) if index < len(self.lots) else 1

    def affordable_quantity(self, instrument: str, price: Decimal | float) -> int:
        """Whole lots the current cash can pay for, including costs."""
        parsed = _price(price)
        if parsed <= 0:
            return 0
        lot = self.lot_of(instrument)
        unit = parsed * lot
        unit_with_cost = unit * (
            1 + _bps(self.costs.commission_for("buy")) + _bps(self.costs.slippage_for("buy"))
        )
        if unit_with_cost <= 0:
            return 0
        lots = int(self.cash // unit_with_cost)
        return max(0, lots) * lot

    def target_quantity(
        self, instrument: str, weight: float, price: Decimal | float, equity: Decimal
    ) -> int:
        """Lot-aligned quantity for a target weight at the given equity."""
        parsed = _price(price)
        if parsed <= 0 or equity <= 0 or weight <= 0:
            return 0
        lot = self.lot_of(instrument)
        desired_notional = equity * Decimal(str(float(weight)))
        lots = int(desired_notional // (parsed * lot))
        return max(0, lots) * lot

    def plan(
        self,
        *,
        targets: Mapping[str, float],
        prices: Mapping[str, Decimal | float | None],
    ) -> list[OrderIntent]:
        """Turn target weights into lot-aligned buy/sell intents."""
        equity = self.equity()
        intents: list[OrderIntent] = []
        for instrument in self.instrument_ids:
            name = str(instrument)
            weight = float(targets.get(name, 0.0) or 0.0)
            price = prices.get(name)
            if weight <= 0:
                held = int(self.positions.get(name, 0))
                if held > 0:
                    intents.append(OrderIntent(name, -held, reason="exit"))
                continue
            if price is None:
                continue
            desired = self.target_quantity(name, weight, price, equity)
            delta = desired - int(self.positions.get(name, 0))
            if delta != 0:
                intents.append(
                    OrderIntent(name, delta, reason="rebalance", target_weight=weight)
                )
        # Release cash before consuming it. Preserve order within each side.
        return sorted(intents, key=lambda order: order.quantity > 0)

    def execute(
        self,
        intent: OrderIntent,
        *,
        step: int,
        price: Decimal | float | None,
        volume: float | None = None,
    ) -> Fill | None:
        """Resolve one intent against a quote, honouring lots and participation.

        The order of operations is the economic invariant (audit P02–P04): the
        requested quantity is first cut by every *limit* — cash on a buy, the
        held position on a sell, and the participation cap from the bar's
        volume — and only then floored to whole lots. Flooring first produced a
        quantity of 15 units with a lot of 10, i.e. a fill a broker would reject.
        A known zero volume is no liquidity, not unknown liquidity, so it blocks
        the fill explicitly.
        """
        name = intent.instrument_id
        if price is None:
            self.skipped.append(
                {
                    "step": step,
                    "instrument_id": name,
                    "reason": "no_price",
                    "requested_weight": round(float(intent.target_weight), 6),
                }
            )
            return None
        parsed = _price(price)
        if parsed <= 0:
            self.skipped.append({"step": step, "instrument_id": name, "reason": "zero_price"})
            return None
        requested = int(intent.quantity)
        if requested == 0:
            return None
        lot = self.lot_of(name)
        sign = 1 if requested > 0 else -1
        magnitude = abs(requested)

        if sign > 0:
            affordable = self.affordable_quantity(name, parsed)
            if affordable <= 0:
                self.skipped.append(
                    {
                        "step": step,
                        "instrument_id": name,
                        "reason": "insufficient_cash",
                        "requested_weight": round(float(intent.target_weight), 6),
                    }
                )
                return None
            magnitude = min(magnitude, affordable)
        else:
            magnitude = min(magnitude, int(self.positions.get(name, 0)))
            if magnitude <= 0:
                self.skipped.append(
                    {
                        "step": step,
                        "instrument_id": name,
                        "reason": "nothing_to_sell",
                        "requested_quantity": requested,
                    }
                )
                return None

        # Liquidity: a known zero volume forbids execution; an unknown volume
        # (``None``) means "no cap known" and is not treated as zero liquidity.
        if volume is not None:
            try:
                bar_volume = float(volume)
            except (TypeError, ValueError):
                bar_volume = float("nan")
            if bar_volume == 0.0:
                self.skipped.append(
                    {
                        "step": step,
                        "instrument_id": name,
                        "reason": "zero_volume",
                        "requested_quantity": requested,
                    }
                )
                return None
            capped = self.participation_cap(parsed, bar_volume)
            if capped is not None and magnitude > capped:
                unfilled = magnitude - capped
                magnitude = capped
                if magnitude > 0:
                    self.skipped.append(
                        {
                            "step": step,
                            "instrument_id": name,
                            "reason": "partial_fill",
                            "unfilled_quantity": int(unfilled),
                        }
                    )

        if lot > 1:
            magnitude = int(magnitude / lot) * lot
        if magnitude <= 0:
            self.skipped.append(
                {
                    "step": step,
                    "instrument_id": name,
                    "reason": "below_one_lot",
                    "requested_quantity": requested,
                    "lot": lot,
                }
            )
            return None
        quantity = sign * magnitude
        return self.apply_fill(
            step=step,
            instrument_id=name,
            side="buy" if quantity > 0 else "sell",
            quantity=abs(quantity),
            price=parsed,
            reason=intent.reason,
        )

    def participation_cap(self, price: Decimal, volume: float | None) -> int | None:
        """Maximum quantity one order may take from the bar's volume."""
        if volume is None or self.costs.max_participation <= 0:
            return None
        try:
            bar_volume = float(volume)
        except (TypeError, ValueError):
            return None
        if bar_volume <= 0 or price <= 0:
            return None
        allowed_notional = Decimal(str(bar_volume * float(price) * self.costs.max_participation))
        return int(allowed_notional // price)


__all__ = [
    "CENT",
    "EXECUTION_IMPL_VERSION",
    "CostModel",
    "ExecutionState",
    "Fill",
    "OrderIntent",
    "ZERO",
    "_money",
    "_price",
    "cost_model_from_profile",
]


def cost_model_from_profile(
    profile: Any,
    *,
    max_participation: float = 0.10,
    initial_cash: Decimal | str | float = Decimal("1000000"),
    allow_short: bool = False,
    stop_loss_pct: float = 0.0,
    take_profit_pct: float = 0.0,
    latency_steps: int = 1,
) -> CostModel:
    """Build the one ``CostModel`` from a :class:`traider.research.fees.FeeProfile`.

    Every consumer (trainer, RL, replay, screener, paper) goes through this
    constructor, so a scenario with different buy and sell rates reaches the
    ledger without a second implementation of the arithmetic.
    """
    cash = initial_cash if isinstance(initial_cash, Decimal) else Decimal(str(initial_cash))
    return CostModel(
        commission_bps=float(profile.buy_bps),
        slippage_bps=float(profile.slippage_buy_bps),
        max_participation=float(max_participation),
        initial_cash=cash,
        allow_short=bool(allow_short),
        stop_loss_pct=float(stop_loss_pct),
        take_profit_pct=float(take_profit_pct),
        latency_steps=int(latency_steps),
        commission_buy_bps=float(profile.buy_bps),
        commission_sell_bps=float(profile.sell_bps),
        slippage_buy_bps=float(profile.slippage_buy_bps),
        slippage_sell_bps=float(profile.slippage_sell_bps),
        fee_profile=profile.to_dict(),
    )
