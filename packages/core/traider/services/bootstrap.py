"""Seed data: risk profiles and the implicit default paper account.

Seeding is idempotent and creates only *configuration*, never market data or
fake trade history (the spec forbids demo data in the working mode).
"""

from __future__ import annotations

import json
from decimal import Decimal

from ..db import get_databases
from ..ids import account_id as new_account_id
from ..timeutil import utc_now_iso

RISK_PROFILES: tuple[dict[str, object], ...] = (
    {
        "profile_id": "conservative",
        "name": "Консервативный",
        "version": 1,
        "limits": {
            "max_position_weight": "0.10",
            "max_gross_exposure": "0.50",
            "max_positions": 5,
            "max_daily_loss": "0.02",
            "max_order_value": "100000",
            "allow_short": False,
            "lot_rounding": "floor",
        },
    },
    {
        "profile_id": "default",
        "name": "Сбалансированный",
        "version": 1,
        "limits": {
            "max_position_weight": "0.20",
            "max_gross_exposure": "0.85",
            "max_positions": 10,
            "max_daily_loss": "0.05",
            "max_order_value": "300000",
            "allow_short": False,
            "lot_rounding": "floor",
        },
    },
    {
        "profile_id": "aggressive",
        "name": "Агрессивный",
        "version": 1,
        "limits": {
            "max_position_weight": "0.35",
            "max_gross_exposure": "1.00",
            "max_positions": 20,
            "max_daily_loss": "0.10",
            "max_order_value": "1000000",
            "allow_short": False,
            "lot_rounding": "floor",
        },
    },
)


def seed_risk_profiles() -> None:
    db = get_databases().oms
    now = utc_now_iso()
    with db.transaction() as tx:
        for profile in RISK_PROFILES:
            tx.execute(
                "INSERT OR IGNORE INTO risk_profiles(profile_id, name, version, limits, created_at)"
                " VALUES(?,?,?,?,?)",
                (
                    profile["profile_id"],
                    profile["name"],
                    profile["version"],
                    json.dumps(profile["limits"]),
                    now,
                ),
            )


DEFAULT_ACCOUNT_NAME = "Виртуальный счёт"


def ensure_default_account() -> str:
    """Create one paper account on first start so the UI has a real context.

    This is a *virtual* account with configurable capital, not demo trading
    data: it starts flat with zero positions and zero fills.
    """
    db = get_databases().oms
    row = db.query_one("SELECT account_id FROM accounts WHERE kind='paper' ORDER BY created_at LIMIT 1")
    if row is not None:
        return str(row["account_id"])

    identifier = new_account_id()
    now = utc_now_iso()
    initial = Decimal("1000000")
    with db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO accounts(account_id, kind, name, currency, mode, status, initial_cash,
                                 cash, buying_power, risk_profile_id, bounds, created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                identifier,
                "paper",
                DEFAULT_ACCOUNT_NAME,
                "RUB",
                "paper",
                "active",
                format(initial, "f"),
                format(initial, "f"),
                format(initial, "f"),
                "default",
                json.dumps({"capital": format(initial, "f")}),
                now,
                now,
            ),
        )
    return identifier


REGISTRY_ACCOUNT_NAME = "БКС"


def ensure_registry_account() -> str:
    """Create the single read-only BCS registry account on first start.

    Idempotent: an existing registry account (of any registry kind) is reused,
    so a database with a legacy registry row never gets a second one. The
    registry account stores no capital; its ``cash``/``buying_power`` stay zero.
    """
    db = get_databases().oms
    row = db.query_one("SELECT account_id FROM accounts WHERE kind='registry' ORDER BY created_at LIMIT 1")
    if row is not None:
        return str(row["account_id"])

    identifier = new_account_id()
    now = utc_now_iso()
    with db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO accounts(account_id, kind, name, currency, mode, status, initial_cash,
                                 cash, buying_power, risk_profile_id, bounds, registry_kind,
                                 created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                identifier,
                "registry",
                REGISTRY_ACCOUNT_NAME,
                "RUB",
                "paper",
                "active",
                "0",
                "0",
                "0",
                "default",
                json.dumps({"capital": "0"}),
                "bcs",
                now,
                now,
            ),
        )
    return identifier
