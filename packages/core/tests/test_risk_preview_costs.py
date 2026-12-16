"""An order preview must charge the same costs the study reports.

Audit §4 «Где подключать»: ``oms/risk.py`` carried its own ``fee_bps`` with a zero
default and nothing ever seeded it, so every confirmation preview said a
100 000 ₽ order costs nothing while the research path charged a scenario. The
preview now prices the order from the same saved :class:`FeeProfile`.

An explicit ``fee_bps`` in the risk profile still wins: it is a deliberate expert
override, and silently ignoring it would be a different divergence.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from traider.db import get_databases
from traider.oms.risk import RiskLimits, _preview_costs, parse_limits


def _limits(**overrides) -> RiskLimits:
    payload = {"max_positions": 5, **overrides}
    return parse_limits(payload)


def test_preview_charges_the_saved_scenario(data_dir: Path) -> None:
    """0 % purchase and 0.03 % sale plus 2 bps slippage per side."""
    get_databases().models.execute(
        "INSERT INTO fee_profiles(profile_id, version, label, status, source, currency,"
        " payload, created_at) VALUES(?,?,?,?,?,?,?,?)",
        (
            "user_scenario",
            1,
            "Ставки покупки и продажи",
            "assumption",
            "user",
            "RUB",
            '{"profile_id":"user_scenario","version":1,"buy_bps":"0","sell_bps":"3",'
            '"slippage_buy_bps":"2","slippage_sell_bps":"2","status":"assumption"}',
            "2026-01-01T00:00:00Z",
        ),
    )
    limits = _limits()
    buy = _preview_costs(limits=limits, side="buy", notional=Decimal("100000"))
    sell = _preview_costs(limits=limits, side="sell", notional=Decimal("100000"))
    # buy: 0 bps fee + 2 bps slippage = 20 ₽; sell: 3 + 2 = 5 bps = 50 ₽.
    assert buy["total"] == Decimal("20.00")
    assert sell["total"] == Decimal("50.00")


def test_preview_is_not_silently_free(data_dir: Path) -> None:
    """The regression: a zero default made every preview show no commission."""
    costs = _preview_costs(limits=_limits(), side="sell", notional=Decimal("100000"))
    assert costs["total"] > Decimal("0"), "a preview must never claim a free order"


def test_an_explicit_fee_bps_override_still_wins(data_dir: Path) -> None:
    limits = _limits(fee_bps="10")
    costs = _preview_costs(limits=limits, side="buy", notional=Decimal("100000"))
    assert costs["total"] == Decimal("100.00")


def test_the_scenario_identity_is_reported_with_the_preview(data_dir: Path) -> None:
    limits = _limits(fee_profile_id="user_scenario", fee_profile_status="assumption")
    described = limits.as_dict()["fee_profile"]
    assert described["profile_id"] == "user_scenario"
    assert described["is_confirmed_tariff"] is False


def test_a_confirmed_tariff_is_flagged_for_operators() -> None:
    limits = _limits(fee_profile_id="tariff", fee_profile_status="confirmed")
    assert limits.as_dict()["fee_profile"]["is_confirmed_tariff"] is True
