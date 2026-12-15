"""Paper OMS: accounts, risk, append-only ledger, orders, outbox, deployments.

Module map (import one direction only — ``oms`` never imports ``routers``):

* :mod:`traider.oms.ledger` — append-only ledger, chained checksums, positions;
* :mod:`traider.oms.accounts` — paper/registry accounts, capital, snapshots;
* :mod:`traider.oms.risk` — risk profile limits and pre-trade checks;
* :mod:`traider.oms.orders` — order state machine, previews, simulated fills;
* :mod:`traider.oms.outbox` — transactional outbox for broker intents;
* :mod:`traider.oms.bcs` — gated BCS connection records (never a fake API);
* :mod:`traider.oms.deployments` — deployment lifecycle and decision batches.

Live trading is closed: no module here talks to a real broker, and no module
fabricates an endpoint, credential or fill.
"""

from __future__ import annotations

__all__ = [
    "accounts",
    "bcs",
    "deployments",
    "ledger",
    "orders",
    "outbox",
    "risk",
]
