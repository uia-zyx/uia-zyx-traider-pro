"""OMS tests: money exactness, ledger chain, risk gates, idempotency, gates.

Every test runs against a throw-away data directory (the shared ``data_dir``
fixture from ``conftest.py`` resets the settings/database singletons), so the
SQLite files never leak between tests.

The assertions here are deliberately about *behaviour the product promises*:

* 0.1 + 0.2 is exact through the whole order → fill → ledger path (no floats);
* the ledger checksum chain is verifiable and a tampered row is detected;
* risk limits (weight, lot rounding, kill switch) actually block;
* ``Idempotency-Key`` replays byte-identical responses and rejects reuse with a
  different payload;
* illegal state transitions are refused;
* live mode and the BCS connection are refused instead of faked.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from traider.db import get_databases
from traider.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ProviderUnavailableError,
    ValidationError,
)
from traider.oms import accounts as accounts_svc
from traider.oms import bcs as bcs_svc
from traider.oms import deployments as dep_svc
from traider.oms import ledger as ledger_svc
from traider.oms import orders as orders_svc
from traider.oms import outbox as outbox_svc
from traider.oms import risk as risk_svc
from traider.services.bootstrap import (
    ensure_default_account,
    ensure_registry_account,
    seed_risk_profiles,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def oms(data_dir):
    """Initialised OMS with seeded risk profiles."""
    from traider.db import get_databases as databases

    for database in databases().all():
        database.initialize()
    seed_risk_profiles()
    return databases().oms


@pytest.fixture()
def api(data_dir, oms):
    """TestClient mounting only the OMS routers.

    The shared ``client`` fixture builds the whole application, which needs every
    other feature router; the OMS surface is verified here in isolation so a
    half-finished router elsewhere cannot mask a defect in this one.
    """
    from fastapi.testclient import TestClient

    from traider.errors import install_error_handlers
    from traider.middleware import MutationGuardMiddleware, RequestContextMiddleware
    from traider.routers import accounts as accounts_router
    from traider.routers import deployments as deployments_router
    from traider.routers import portfolio as portfolio_router

    from fastapi import FastAPI

    app = FastAPI(strict_content_type=True)
    app.add_middleware(MutationGuardMiddleware)
    app.add_middleware(RequestContextMiddleware)
    install_error_handlers(app)
    for module in (accounts_router, portfolio_router, deployments_router):
        app.include_router(module.router)
    with TestClient(app) as test_client:
        yield test_client


def _paper_account(
    *,
    name: str = "Тестовый счёт",
    initial_cash: str = "1000000",
    risk_profile_id: str = "default",
    expert: bool = False,
) -> str:
    view = accounts_svc.create_account(
        name=name,
        kind="paper",
        mode="paper",
        currency="RUB",
        initial_cash=Decimal(initial_cash),
        risk_profile_id=risk_profile_id,
        expert=expert,
        actor="test",
    )
    return view.account_id


def _rule(instrument_id: str = "MOEX:EQ:TEST", lot_size: int = 1) -> None:
    risk_svc.upsert_instrument_rule(
        instrument_id=instrument_id, lot_size=lot_size, source="manual-expert"
    )


def _submit(account_id: str, *, quantity: int = 10, price: str = "100", **kwargs):
    """Preview then submit, returning the order view."""
    instrument_id = kwargs.pop("instrument_id", "MOEX:EQ:TEST")
    side = kwargs.pop("side", "buy")
    preview = orders_svc.build_preview(
        account_id=account_id,
        instrument_id=instrument_id,
        side=side,
        quantity=quantity,
        order_type="limit",
        price=Decimal(price),
        expert=kwargs.pop("expert", False),
    )
    assert preview.allowed, preview.reasons
    return orders_svc.create_order(
        orders_svc.CreateOrderRequest(
            account_id=account_id,
            instrument_id=instrument_id,
            side=side,
            quantity=quantity,
            order_type="limit",
            price=Decimal(price),
            client_order_id=kwargs.pop("client_order_id", f"c-{quantity}-{price}"),
            preview_id=preview.preview_id,
            source="manual",
            **kwargs,
        )
    )


# ---------------------------------------------------------------------------
# 1. Money exactness: 0.1 + 0.2 through order → fill → ledger
# ---------------------------------------------------------------------------


def test_a_manual_fill_pays_the_scenario_commission(oms):
    """A hand-entered execution must not be recorded as commission-free."""
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="100000")
    order = _submit(account_id, quantity=10, price="100", client_order_id="manual-fee-1")
    result = orders_svc.apply_fill(
        orders_svc.FillRequest(
            order_id=order.order_id,
            quantity=10,
            price=Decimal("100"),
            # The client sends no fee at all; the server must still charge one.
            fee=Decimal("0"),
            expert=True,
        )
    )
    assert Decimal(result.fill["fee"]) > Decimal("0"), (
        "a manual fill without an explicit override must be priced by the scenario"
    )
    detail = result.fill.get("detail") or {}
    assert detail.get("fee_source") == "fee_profile"
    assert Decimal(str(detail.get("computed_fee"))) == Decimal(result.fill["fee"])


def test_an_explicit_expert_fee_is_journalled_as_an_override(oms):
    """A deliberate expert fee is allowed, but never silent."""
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="100000")
    order = _submit(account_id, quantity=10, price="100", client_order_id="manual-fee-2")
    result = orders_svc.apply_fill(
        orders_svc.FillRequest(
            order_id=order.order_id,
            quantity=10,
            price=Decimal("100"),
            fee=Decimal("1.23"),
            expert=True,
            explicit_fee=True,
        )
    )
    assert Decimal(result.fill["fee"]) == Decimal("1.23")
    detail = result.fill.get("detail") or {}
    assert detail.get("fee_source") == "expert_override"
    assert "fee_difference" in detail


def test_two_fills_in_one_run_use_one_paper_account(oms):
    """The account rule is unchanged: one paper account, many orders."""
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="100000")
    first = _submit(account_id, quantity=10, price="100", client_order_id="two-1")
    second = _submit(account_id, quantity=10, price="100", client_order_id="two-2")
    orders_svc.apply_fill(
        orders_svc.FillRequest(order_id=first.order_id, quantity=10, price=Decimal("100"), expert=True)
    )
    result = orders_svc.apply_fill(
        orders_svc.FillRequest(order_id=second.order_id, quantity=10, price=Decimal("100"), expert=True)
    )
    assert result.order.status == "filled"
    assert (result.fill.get("detail") or {}).get("fee_source") == "fee_profile"


def test_decimal_money_is_exact_through_fill_and_ledger(oms):
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="1000")

    order = _submit(account_id, quantity=3, price="0.1", client_order_id="exact-1")
    assert order.status == "submitted"
    assert order.price == "0.1"

    result = orders_svc.apply_fill(
        orders_svc.FillRequest(
            order_id=order.order_id,
            quantity=3,
            price=Decimal("0.1"),
            fee=Decimal("0.2"),
            expert=True,
            # This test pins decimal exactness of the money path, so it books a
            # deliberate expert fee rather than the computed scenario fee.
            explicit_fee=True,
        )
    )
    # 3 * 0.1 cash out plus a 0.2 fee, all in exact decimal arithmetic.
    assert result.cash_after == "999.5"
    assert result.realized_pnl == "0"

    entries, total = ledger_svc.entries(account_id)
    assert total >= 2
    amounts = {entry["entry_type"]: entry["amount"] for entry in entries}
    assert amounts["trade_buy"] == "-0.3"
    assert amounts["fee"] == "-0.2"

    verification = ledger_svc.verify(account_id)
    assert verification["chain_ok"] is True
    assert verification["cash_matches"] is True
    assert verification["cash_recorded"] == "999.5"
    # No float drift anywhere: the recorded cash is exactly 1000 - 0.3 - 0.2.
    assert Decimal(verification["cash_recorded"]) == Decimal("1000") - Decimal("0.3") - Decimal(
        "0.2"
    )


def test_no_float_is_used_for_money(oms):
    """A float would give 0.30000000000000004; the ledger must not."""
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="10")
    order = _submit(account_id, quantity=1, price="0.1", client_order_id="f-1")
    orders_svc.apply_fill(
        orders_svc.FillRequest(
            order_id=order.order_id,
            quantity=1,
            price=Decimal("0.2"),
            fee=Decimal("0.1"),
            expert=True,
            explicit_fee=True,
        )
    )
    verification = ledger_svc.verify(account_id)
    assert verification["cash_recorded"] == "9.7"
    assert "0000000" not in verification["cash_recorded"]


# ---------------------------------------------------------------------------
# 2. Ledger checksum chain and tamper detection
# ---------------------------------------------------------------------------


def test_ledger_chain_verifies_and_detects_tampering(oms):
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="1000")
    order = _submit(account_id, quantity=5, price="10", client_order_id="tamper-1")
    orders_svc.apply_fill(
        orders_svc.FillRequest(
            order_id=order.order_id, quantity=5, price=Decimal("10"), expert=True
        )
    )

    clean = ledger_svc.verify(account_id)
    assert clean["ok"] is True
    assert clean["chain_ok"] is True
    assert clean["mismatches"] == 0
    assert clean["first_bad_seq"] is None

    db = get_databases()
    row = db.oms.query_one(
        "SELECT entry_id, amount FROM ledger_entries WHERE account_id=? AND entry_type='trade_buy'",
        (account_id,),
    )
    assert row is not None
    with db.oms.transaction() as tx:
        tx.execute(
            "UPDATE ledger_entries SET amount=? WHERE entry_id=?",
            ("-49", str(row["entry_id"])),
        )

    tampered = ledger_svc.verify(account_id)
    assert tampered["ok"] is False
    assert tampered["chain_ok"] is False
    assert tampered["first_bad_seq"] is not None
    assert "контрольная сумма" in tampered["first_bad_reason"]


def test_ledger_seq_is_dense_and_append_only(oms):
    account_id = _paper_account(initial_cash="500")
    entries, _ = ledger_svc.entries(account_id)
    seqs = sorted(entry["seq"] for entry in entries)
    assert seqs == list(range(1, len(seqs) + 1))
    # No update/delete API exists; re-verification is stable.
    assert ledger_svc.verify(account_id)["ok"] is True


# ---------------------------------------------------------------------------
# 3. Risk gates
# ---------------------------------------------------------------------------


def test_position_weight_limit_rejects(oms):
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="100000")  # 20% = 20 000
    preview = orders_svc.build_preview(
        account_id=account_id,
        instrument_id="MOEX:EQ:TEST",
        side="buy",
        quantity=10,
        order_type="limit",
        price=Decimal("10000"),  # 100 000 notional = 100% of capital
    )
    assert preview.allowed is False
    assert any("вес позиции" in reason for reason in preview.reasons)
    assert any("max_position_weight" in check.name for check in preview.decision.checks)


def test_lot_rounding_is_applied_and_reported(oms):
    _rule(lot_size=10)
    account_id = _paper_account(initial_cash="1000000")
    preview = orders_svc.build_preview(
        account_id=account_id,
        instrument_id="MOEX:EQ:TEST",
        side="buy",
        quantity=25,
        order_type="limit",
        price=Decimal("100"),
    )
    assert preview.allowed is True
    # floor(25 / 10) * 10 == 20
    assert preview.decision.quantity == 20
    assert any("округлено" in warning for warning in preview.warnings)


def test_missing_instrument_rule_blocks_without_expert(oms):
    account_id = _paper_account(initial_cash="1000000")
    preview = orders_svc.build_preview(
        account_id=account_id,
        instrument_id="MOEX:EQ:UNKNOWN",
        side="buy",
        quantity=1,
        order_type="limit",
        price=Decimal("100"),
    )
    assert preview.allowed is False
    assert any("лот" in reason or "правил" in reason for reason in preview.reasons)

    expert_preview = orders_svc.build_preview(
        account_id=account_id,
        instrument_id="MOEX:EQ:UNKNOWN",
        side="buy",
        quantity=1,
        order_type="limit",
        price=Decimal("100"),
        expert=True,
    )
    assert expert_preview.allowed is True
    assert any("эксперт" in warning.lower() for warning in expert_preview.warnings)


def test_kill_switch_blocks_new_orders(oms):
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="1000000")
    assert orders_svc.build_preview(
        account_id=account_id,
        instrument_id="MOEX:EQ:TEST",
        side="buy",
        quantity=1,
        order_type="limit",
        price=Decimal("100"),
    ).allowed is True

    risk_svc.set_kill_switch(account_id=account_id, reason="тестовая остановка", actor="test")
    blocked = orders_svc.build_preview(
        account_id=account_id,
        instrument_id="MOEX:EQ:TEST",
        side="buy",
        quantity=1,
        order_type="limit",
        price=Decimal("100"),
    )
    assert blocked.allowed is False
    assert any("остановлена" in reason for reason in blocked.reasons)

    switches = risk_svc.active_kill_switches(account_id)
    assert len(switches) == 1
    risk_svc.clear_kill_switch(switches[0].switch_id, actor="test")
    assert risk_svc.active_kill_switches(account_id) == []
    assert orders_svc.build_preview(
        account_id=account_id,
        instrument_id="MOEX:EQ:TEST",
        side="buy",
        quantity=1,
        order_type="limit",
        price=Decimal("100"),
    ).allowed is True


# ---------------------------------------------------------------------------
# 4. Idempotency
# ---------------------------------------------------------------------------


def test_idempotency_key_replays_and_rejects_reuse(api, oms):
    account_id = _paper_account(initial_cash="1000000")
    _rule(lot_size=1)
    preview = orders_svc.build_preview(
        account_id=account_id,
        instrument_id="MOEX:EQ:TEST",
        side="buy",
        quantity=1,
        order_type="limit",
        price=Decimal("100"),
    )
    body = {
        "account_id": account_id,
        "client_order_id": "idem-1",
        "preview_id": preview.preview_id,
        "instrument_id": "MOEX:EQ:TEST",
        "side": "buy",
        "quantity": 1,
        "order_type": "limit",
        "price": "100",
    }
    headers = {"Idempotency-Key": "test-key-1"}

    first = api.post("/api/accounts/orders", json=body, headers=headers)
    assert first.status_code == 201, first.text
    replay = api.post("/api/accounts/orders", json=body, headers=headers)
    assert replay.status_code == 201
    assert replay.json() == first.json()
    assert replay.headers.get("Idempotent-Replayed") == "true"

    changed = dict(body, quantity=2)
    conflict = api.post("/api/accounts/orders", json=changed, headers=headers)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_key_reuse"

    missing = api.post("/api/accounts/orders", json=body)
    assert missing.status_code == 422
    assert missing.json()["error"]["code"] == "idempotency_key_required"


# ---------------------------------------------------------------------------
# 5. Illegal transitions
# ---------------------------------------------------------------------------


def test_illegal_order_transitions_are_refused(oms):
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="1000000")
    order = _submit(account_id, quantity=1, price="100", client_order_id="trans-1")

    orders_svc.assert_transition("submitted", "filled")  # legal
    with pytest.raises(ConflictError):
        orders_svc.assert_transition("filled", "submitted")
    with pytest.raises(ValidationError):
        orders_svc.assert_transition("submitted", "no-such-status")

    cancelled = orders_svc.cancel_order(order.order_id, reason="тест", actor="test")
    assert cancelled.status == "cancelled"
    with pytest.raises(ConflictError):
        orders_svc.cancel_order(order.order_id, reason="повтор", actor="test")


def test_fill_requires_expert_flag_and_fillable_status(oms):
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="1000000")
    order = _submit(account_id, quantity=2, price="100", client_order_id="expert-1")

    with pytest.raises(ForbiddenError):
        orders_svc.apply_fill(
            orders_svc.FillRequest(
                order_id=order.order_id, quantity=1, price=Decimal("100"), expert=False
            )
        )

    orders_svc.cancel_order(order.order_id, reason="тест", actor="test")
    with pytest.raises(ConflictError):
        orders_svc.apply_fill(
            orders_svc.FillRequest(
                order_id=order.order_id, quantity=1, price=Decimal("100"), expert=True
            )
        )


def test_stale_preview_is_rejected(oms):
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="1000000")
    preview = orders_svc.build_preview(
        account_id=account_id,
        instrument_id="MOEX:EQ:TEST",
        side="buy",
        quantity=1,
        order_type="limit",
        price=Decimal("100"),
    )
    assert preview.allowed is True
    # Submitting different inputs than the ones previewed must fail.
    with pytest.raises(ConflictError) as excinfo:
        orders_svc.create_order(
            orders_svc.CreateOrderRequest(
                account_id=account_id,
                instrument_id="MOEX:EQ:TEST",
                side="buy",
                quantity=5,
                order_type="limit",
                price=Decimal("100"),
                client_order_id="stale-1",
                preview_id=preview.preview_id,
            )
        )
    assert excinfo.value.code == "preview_stale"


# ---------------------------------------------------------------------------
# 6. Live mode is refused
# ---------------------------------------------------------------------------


def test_live_account_creation_is_forbidden(oms):
    with pytest.raises(ForbiddenError) as excinfo:
        accounts_svc.create_account(name="Реальный", kind="paper", mode="live")
    assert excinfo.value.code == "live_disabled"
    assert "БКС" in excinfo.value.message


def test_registry_account_cannot_hold_capital(oms):
    with pytest.raises(ValidationError) as excinfo:
        accounts_svc.create_account(
            name="Реестр", kind="registry", mode="paper", initial_cash=Decimal("100")
        )
    assert excinfo.value.code == "registry_capital_not_allowed"


def test_second_paper_account_is_rejected(api, oms):
    first = api.post("/api/v1/accounts", json={"name": "Первый", "initial_cash": "1000"})
    assert first.status_code == 201, first.text

    second = api.post("/api/v1/accounts", json={"name": "Второй", "initial_cash": "1000"})
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "paper_account_exists"
    assert "paper" in second.json()["error"]["message"]
    assert second.json()["error"]["message"].lower().startswith("виртуальный")


def test_second_registry_account_is_rejected(api, oms):
    first = api.post(
        "/api/v1/accounts",
        json={"name": "БКС", "kind": "registry", "registry_kind": "bcs"},
    )
    assert first.status_code == 201, first.text

    second = api.post(
        "/api/v1/accounts",
        json={"name": "БКС-2", "kind": "registry", "registry_kind": "bcs"},
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "registry_account_exists"


def test_registry_with_unsupported_kind_is_rejected(api, oms):
    response = api.post(
        "/api/v1/accounts",
        json={"name": "Реестр", "kind": "registry", "registry_kind": "other"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "registry_kind_not_allowed"
    assert "bcs" in response.json()["error"]["message"].lower()


def test_bootstrap_accounts_are_idempotent(oms):
    paper_id = ensure_default_account()
    assert ensure_default_account() == paper_id

    registry_id = ensure_registry_account()
    assert ensure_registry_account() == registry_id
    assert registry_id != paper_id

    counts = get_databases().oms.query_one(
        "SELECT SUM(kind='paper') AS papers, SUM(kind='registry') AS registries FROM accounts"
    )
    assert int(counts["papers"]) == 1
    assert int(counts["registries"]) == 1

    registry = accounts_svc.get_account(registry_id)
    assert registry.kind == "registry"
    assert registry.registry_kind == "bcs"
    assert registry.name == "БКС"
    assert registry.currency == "RUB"
    assert registry.mode == "paper"
    assert registry.status == "active"
    assert registry.initial_cash == "0"
    assert registry.cash == "0"
    assert registry.buying_power == "0"
    assert registry.bounds.get("capital") == "0"


def test_bootstrap_reuses_existing_registry_account(oms):
    existing = accounts_svc.create_account(
        name="Старый реестр", kind="registry", mode="paper", registry_kind="bcs"
    )
    assert ensure_registry_account() == existing.account_id
    count = get_databases().oms.scalar("SELECT COUNT(*) FROM accounts WHERE kind='registry'")
    assert int(count) == 1


# ---------------------------------------------------------------------------
# 7. BCS connection: honest, gated, no invented endpoints
# ---------------------------------------------------------------------------


def test_bcs_connection_stays_unconfigured_and_connect_is_503(oms):
    connection = bcs_svc.create_connection(label="БКС", note="тест")
    assert connection.status == "unconfigured"
    assert connection.endpoint == ""
    assert connection.credentials_ref == ""
    assert connection.live_confirmed is False
    assert connection.capabilities["official_api"] is False

    with pytest.raises(ProviderUnavailableError) as excinfo:
        bcs_svc.connect(connection.connection_id)
    assert excinfo.value.code == "provider_unavailable"
    assert "БКС" in excinfo.value.message

    with pytest.raises(ProviderUnavailableError):
        bcs_svc.trade()

    capabilities = bcs_svc.capabilities()
    assert capabilities["live_available"] is False
    assert capabilities["official_api_confirmed"] is False


def test_bcs_rejects_non_https_endpoint_and_secrets(oms):
    with pytest.raises(ValidationError):
        bcs_svc.create_connection(label="БКС", endpoint="http://insecure.example")
    with pytest.raises(ValidationError):
        bcs_svc.create_connection(label="БКС", endpoint="example.com")
    with pytest.raises(ValidationError):
        bcs_svc.create_connection(label="БКС", credentials_ref="password=hunter2")

    stored = bcs_svc.create_connection(
        label="БКС", endpoint="https://example.invalid/api", credentials_ref="BCS_KEY_REF"
    )
    # A client-supplied URL is stored as an unverified operator note only.
    assert stored.live_confirmed is False
    assert stored.status == "unconfigured"
    assert stored.capabilities["endpoint_verified"] is False


def test_bcs_connect_endpoint_returns_503(api, oms):
    created = api.post("/api/v1/bcs/connections", json={"label": "БКС"})
    assert created.status_code == 201, created.text
    connection_id = created.json()["connection_id"]
    assert created.json()["live_confirmed"] is False

    response = api.post(f"/api/v1/bcs/connections/{connection_id}/connect")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_unavailable"


# ---------------------------------------------------------------------------
# 8. Outbox: intents are staged, unknown is never success
# ---------------------------------------------------------------------------


def test_outbox_intent_lifecycle_and_unknown_outcome(oms):
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="1000000")
    order = _submit(account_id, quantity=1, price="100", client_order_id="outbox-1")

    intent = outbox_svc.create_intent(
        outbox_svc.IntentRequest(
            account_id=account_id,
            client_order_id="outbox-1",
            quantity=1,
            side="buy",
            instrument_id="MOEX:EQ:TEST",
            price=Decimal("100"),
            order_id=order.order_id,
        )
    )
    assert intent.status == "pending"

    # The same (account, client_order_id) is the same intent — no double send.
    duplicate = outbox_svc.create_intent(
        outbox_svc.IntentRequest(
            account_id=account_id,
            client_order_id="outbox-1",
            quantity=1,
            side="buy",
            instrument_id="MOEX:EQ:TEST",
            order_id=order.order_id,
        )
    )
    assert duplicate.intent_id == intent.intent_id

    claimed = outbox_svc.claim(account_id, worker="worker-1")
    assert len(claimed) == 1
    assert claimed[0].status == "claimed"
    assert claimed[0].attempts == 1
    # A second worker gets nothing: the intent is already claimed.
    assert outbox_svc.claim(account_id, worker="worker-2") == []

    unknown = outbox_svc.mark_intent_unknown(
        intent.intent_id, reason="ответ брокера не получен"
    )
    assert unknown.status == "unknown"

    report = outbox_svc.reconcile(account_id)
    assert report["counts"].get("unknown") == 1
    assert report["needs_manual"] >= 1
    assert report["auto_fix_applied"] is False
    assert any(entry["verdict"] == "unknown" for entry in report["entries"])

    state = outbox_svc.status(account_id)
    assert state["unknown"] == 1
    assert state["live_enabled"] is False
    assert state["transport"] == "local-only"


def test_outbox_ack_requires_broker_reference(oms):
    account_id = _paper_account(initial_cash="1000")
    intent = outbox_svc.create_intent(
        outbox_svc.IntentRequest(
            account_id=account_id,
            client_order_id="ack-1",
            quantity=1,
            side="buy",
            instrument_id="MOEX:EQ:TEST",
        )
    )
    outbox_svc.claim(account_id, worker="w")
    with pytest.raises(ValidationError):
        outbox_svc.ack(intent.intent_id, broker_ref="   ")
    acked = outbox_svc.ack(intent.intent_id, broker_ref="BCS-123")
    assert acked.status == "acked"
    assert acked.broker_ref == "BCS-123"


def test_outbox_refuses_live_account(oms):
    account_id = _paper_account(initial_cash="1000")
    db = get_databases()
    with db.oms.transaction() as tx:
        tx.execute("UPDATE accounts SET mode='live' WHERE account_id=?", (account_id,))
    with pytest.raises(ProviderUnavailableError):
        outbox_svc.create_intent(
            outbox_svc.IntentRequest(
                account_id=account_id,
                client_order_id="live-1",
                quantity=1,
                side="buy",
                instrument_id="MOEX:EQ:TEST",
            )
        )


# ---------------------------------------------------------------------------
# 9. Deployments
# ---------------------------------------------------------------------------


def _seed_model(model_id: str = "mdl-test", *, approved: bool = True) -> str:
    db = get_databases()
    now = "2026-01-01T00:00:00Z"
    with db.models.transaction() as tx:
        tx.execute(
            """
            INSERT INTO models(model_id, name, algorithm, dataset, status, checkpoint_kind,
                               created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?)
            """,
            (model_id, "Тестовая модель", "Ridge", "MOEX:EQ:TEST", "approved", "exact", now, now),
        )
        if approved:
            tx.execute(
                """
                INSERT INTO model_approvals(approval_id, model_id, kind, actor, reason,
                                            approved, created_at)
                VALUES(?,?,?,?,?,?,?)
                """,
                ("apr-1", model_id, "paper", "test", "проверено", 1, now),
            )
    return model_id


def test_deployment_validation_requires_paper_approval(oms):
    model_id = _seed_model("mdl-unapproved", approved=False)
    account_id = _paper_account(initial_cash="1000")
    report = dep_svc.validate_deployment(model_id=model_id, account_id=account_id)
    assert report.valid is False
    assert any("paper-approval" in error for error in report.errors)


def test_deployment_lifecycle_and_no_automatic_worker(oms):
    model_id = _seed_model("mdl-ok")
    account_id = _paper_account(initial_cash="1000000")
    _rule(lot_size=1)

    deployment = dep_svc.create_deployment(
        dep_svc.CreateDeploymentRequest(
            name="Тестовое развёртывание", model_id=model_id, account_id=account_id
        )
    )
    assert deployment.status == "draft"
    assert deployment.runtime["automatic_worker"] is False

    validated = dep_svc.validate_and_advance(deployment.deployment_id)
    assert validated.status == "validated"

    running = dep_svc.start(deployment.deployment_id)
    assert running.status == "running"

    with pytest.raises(ConflictError):
        dep_svc.validate_and_advance(deployment.deployment_id)

    beat = dep_svc.heartbeat(deployment.deployment_id, note="проверка", actor="test")
    assert beat["automatic_worker"] is False
    assert beat["heartbeats"] == 1

    paused = dep_svc.pause(deployment.deployment_id)
    assert paused.status == "paused"
    resumed = dep_svc.start(deployment.deployment_id)
    assert resumed.status == "running"
    stopped = dep_svc.stop(deployment.deployment_id)
    assert stopped.status == "stopped"
    with pytest.raises(ConflictError):
        dep_svc.start(deployment.deployment_id)

    runtime = dep_svc.runtime_payload(deployment.deployment_id)
    assert runtime["automatic_worker"] is False
    assert runtime["status"] == "stopped"


def test_deployment_decisions_become_intents_not_orders(oms):
    model_id = _seed_model("mdl-dec")
    account_id = _paper_account(initial_cash="1000000")
    _rule(lot_size=1)
    deployment = dep_svc.create_deployment(
        dep_svc.CreateDeploymentRequest(
            name="Решения", model_id=model_id, account_id=account_id
        )
    )
    dep_svc.validate_and_advance(deployment.deployment_id)
    dep_svc.start(deployment.deployment_id)

    before = get_databases().oms.scalar(
        "SELECT COUNT(*) FROM orders WHERE account_id=?", (account_id,)
    )
    result = dep_svc.submit_decisions(
        deployment.deployment_id,
        [
            dep_svc.Decision(
                instrument_id="MOEX:EQ:TEST", side="buy", quantity=10, price=Decimal("100")
            )
        ],
        actor="test",
    )
    assert result.accepted == 1
    assert result.orders_placed == 0
    after = get_databases().oms.scalar(
        "SELECT COUNT(*) FROM orders WHERE account_id=?", (account_id,)
    )
    # Decisions never place orders: the count is unchanged.
    assert int(after) == int(before)

    intents, total = outbox_svc.list_intents(account_id=account_id)
    assert total == 1
    assert intents[0].status == "pending"


def test_deployment_rejects_live_account(oms):
    model_id = _seed_model("mdl-live")
    account_id = _paper_account(initial_cash="1000")
    db = get_databases()
    with db.oms.transaction() as tx:
        tx.execute("UPDATE accounts SET mode='live' WHERE account_id=?", (account_id,))
    with pytest.raises(ValidationError):
        dep_svc.create_deployment(
            dep_svc.CreateDeploymentRequest(
                name="Реальное", model_id=model_id, account_id=account_id
            )
        )


# ---------------------------------------------------------------------------
# 10. HTTP surface: accounting, ledger verify, reconcile
# ---------------------------------------------------------------------------


def test_account_endpoints_and_ledger_verify(api, oms):
    created = api.post(
        "/api/v1/accounts",
        json={"name": "Счёт из API", "initial_cash": "5000"},
    )
    assert created.status_code == 201, created.text
    account_id = created.json()["account_id"]
    assert created.json()["mode"] == "paper"
    assert created.json()["live_enabled"] is False

    listed = api.get("/api/v1/accounts")
    assert listed.status_code == 200
    assert any(item["account_id"] == account_id for item in listed.json()["items"])

    fetched = api.get(f"/api/accounts/{account_id}")
    assert fetched.status_code == 200
    assert fetched.json()["cash"] == "5000"

    verify = api.get(f"/api/accounts/{account_id}/ledger/verify")
    assert verify.status_code == 200
    assert verify.json()["ok"] is True
    assert verify.json()["cash_recorded"] == "5000"

    reconcile = api.get(f"/api/accounts/{account_id}/reconcile")
    assert reconcile.status_code == 200
    body = reconcile.json()
    assert body["report_only"] is True
    assert body["account_id"] == account_id

    summary = api.get("/api/v1/accounts/summary")
    assert summary.status_code == 200
    assert any(item["account_id"] == account_id for item in summary.json()["items"])


def test_live_account_via_api_returns_403(api, oms):
    response = api.post(
        "/api/v1/accounts", json={"name": "Реальный", "mode": "live"}
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "live_disabled"


def test_unknown_account_is_404(api, oms):
    response = api.get("/api/accounts/acc-does-not-exist")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "account_not_found"
    with pytest.raises(NotFoundError):
        accounts_svc.get_account("acc-does-not-exist")


def test_paper_fill_endpoint_books_money(api, oms):
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="1000")
    preview = api.post(
        "/api/accounts/orders/preview",
        json={
            "account_id": account_id,
            "instrument_id": "MOEX:EQ:TEST",
            "side": "buy",
            "quantity": 2,
            "order_type": "limit",
            "price": "10",
        },
    )
    assert preview.status_code == 200, preview.text
    preview_id = preview.json()["preview_id"]
    assert preview.json()["allowed"] is True

    submitted = api.post(
        "/api/accounts/orders",
        json={
            "account_id": account_id,
            "client_order_id": "api-fill-1",
            "preview_id": preview_id,
            "instrument_id": "MOEX:EQ:TEST",
            "side": "buy",
            "quantity": 2,
            "order_type": "limit",
            "price": "10",
        },
        headers={"Idempotency-Key": "api-fill-key"},
    )
    assert submitted.status_code == 201, submitted.text
    order_id = submitted.json()["order_id"]

    filled = api.post(
        f"/api/paper/orders/{order_id}/fills",
        json={"expert": True, "quantity": 2, "price": "10", "fee": "0.5", "explicit_fee": True},
    )
    assert filled.status_code == 200, filled.text
    assert filled.json()["simulated"] is True
    assert filled.json()["order_status"] == "filled"

    verify = api.get(f"/api/accounts/{account_id}/ledger/verify")
    assert verify.json()["cash_recorded"] == "979.5"


def test_kill_switch_endpoint_blocks_order_submission(api, oms):
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="1000000")
    engaged = api.post(
        "/api/risk/kill-switch",
        json={"account_id": account_id, "reason": "остановка через API"},
    )
    assert engaged.status_code == 201, engaged.text
    assert engaged.json()["active"] is True

    preview = api.post(
        "/api/accounts/orders/preview",
        json={
            "account_id": account_id,
            "instrument_id": "MOEX:EQ:TEST",
            "side": "buy",
            "quantity": 1,
            "order_type": "limit",
            "price": "100",
        },
    )
    assert preview.status_code == 200
    assert preview.json()["allowed"] is False


# ---------------------------------------------------------------------------
# 11. Module boundaries
# ---------------------------------------------------------------------------


def test_oms_package_does_not_import_routers():
    """The service layer must stay independent of the HTTP layer."""
    import ast
    import pathlib

    import traider.oms as oms_package

    root = pathlib.Path(oms_package.__file__).parent
    offenders: list[str] = []
    for path in root.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "routers" in node.module:
                offenders.append(f"{path.name}:{node.lineno}")
            elif isinstance(node, ast.Import) and any(
                "routers" in alias.name for alias in node.names
            ):
                offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == [], f"oms modules must not import routers: {offenders}"


def test_orders_are_persisted_with_their_risk_decision(oms):
    _rule(lot_size=1)
    account_id = _paper_account(initial_cash="1000000")
    order = _submit(account_id, quantity=1, price="100", client_order_id="persist-1")
    row = get_databases().oms.query_one(
        "SELECT preview, risk_decision FROM orders WHERE order_id=?", (order.order_id,)
    )
    assert row is not None
    assert json.loads(row["risk_decision"])["allowed"] is True
    assert json.loads(row["preview"])["preview_id"] == order.preview.get(
        "preview_id", json.loads(row["preview"])["preview_id"]
    )
