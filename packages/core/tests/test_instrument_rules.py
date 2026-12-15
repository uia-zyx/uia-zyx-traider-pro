"""Regression: lot size and price step resolve from the exchange catalog.

The spec says lot and tick come *from the catalog* (discovery obtains them from
MOEX) and that the expert ``instrument_rules`` entry must not silently replace
the exchange one. This test pins that precedence:

* a catalog-only instrument is tradable using MOEX lot/step;
* an expert rule overrides the catalog;
* an instrument absent from both is still blocked with an explanatory reason.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from traider.oms import risk as risk_svc
from traider.oms import accounts as accounts_svc
from traider.oms import orders as orders_svc
from traider.oms.ledger import money_text


@pytest.fixture()
def oms(data_dir):
    """Initialised OMS databases with seeded risk profiles."""
    from traider.db import get_databases as databases
    from traider.services.bootstrap import seed_risk_profiles

    for database in databases().all():
        database.initialize()
    seed_risk_profiles()
    return databases().oms


def _seed_catalog(instrument_id: str, *, lot_size: int = 10, min_step: str = "0.01") -> None:
    from traider.db import get_databases

    market = get_databases().market
    market.execute(
        """
        INSERT INTO instruments(instrument_id, secid, board, short_name, lot_size, min_step,
                                price_step, currency, trading_status, discovered_at, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            instrument_id,
            "SBER",
            "TQBR",
            "Сбербанк",
            lot_size,
            min_step,
            min_step,
            "RUB",
            "T",
            "2024-01-01T00:00:00Z",
            "2024-01-01T00:00:00Z",
        ),
    )


def _account() -> str:
    from traider.services.bootstrap import seed_risk_profiles

    seed_risk_profiles()
    view = accounts_svc.create_account(
        name="catalog rule test",
        initial_cash="1000000",
        risk_profile_id="default",
        actor="test",
    )
    return view.account_id


def test_catalog_lot_resolves_without_expert_rule(oms) -> None:
    instrument = "inst_catalog_lot"
    _seed_catalog(instrument, lot_size=10, min_step="0.01")
    account_id = _account()

    rule = risk_svc.get_instrument_rule(instrument)
    assert rule is not None
    assert rule.lot_size == 10
    assert rule.price_step == Decimal("0.01")
    assert rule.source == "moex-iss"

    preview = orders_svc.build_preview(
        account_id=account_id,
        instrument_id=instrument,
        side="buy",
        quantity=10,
        order_type="limit",
        price=Decimal("250.50"),
    )
    assert preview.allowed, preview.reasons
    assert preview.decision.quantity == 10


def test_catalog_lot_rejects_sub_lot_quantity(oms) -> None:
    """Buying 1 share when the lot is 10 must be rejected, not rounded to zero."""
    instrument = "inst_catalog_sub_lot"
    _seed_catalog(instrument, lot_size=10)
    account_id = _account()

    preview = orders_svc.build_preview(
        account_id=account_id,
        instrument_id=instrument,
        side="buy",
        quantity=1,
        order_type="limit",
        price=Decimal("250.50"),
    )
    assert preview.allowed is False
    assert any("лот" in reason for reason in preview.reasons)


def test_catalog_lot_rounds_quantity_to_lot(oms) -> None:
    instrument = "inst_catalog_round"
    _seed_catalog(instrument, lot_size=10)
    account_id = _account()

    preview = orders_svc.build_preview(
        account_id=account_id,
        instrument_id=instrument,
        side="buy",
        quantity=15,
        order_type="limit",
        price=Decimal("250.50"),
    )
    assert preview.allowed is True
    assert preview.decision.quantity == 10
    assert any("округлено" in warning for warning in preview.warnings)


def test_expert_rule_overrides_catalog_lot(oms) -> None:
    instrument = "inst_catalog_override"
    _seed_catalog(instrument, lot_size=10)
    risk_svc.upsert_instrument_rule(
        instrument_id=instrument, lot_size=1, source="manual-expert"
    )

    rule = risk_svc.get_instrument_rule(instrument)
    assert rule is not None
    assert rule.lot_size == 1
    assert rule.source == "manual-expert"


def test_unknown_instrument_still_blocks(oms) -> None:
    """No catalog row and no expert rule: the block must stay explicit."""
    account_id = _account()
    preview = orders_svc.build_preview(
        account_id=account_id,
        instrument_id="inst_never_seen",
        side="buy",
        quantity=1,
        order_type="limit",
        price=Decimal("100"),
    )
    assert preview.allowed is False
    assert any("справочник" in reason or "лот" in reason for reason in preview.reasons)
