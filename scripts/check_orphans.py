"""Report orphan rows for deleted test accounts (read-only)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

OMS_DB = Path("/var/lib/traider/oms.sqlite3")
IDS = ("acc_23eab00de6eb4e2a86a534ddadb2ac1a", "acc_e3a18c36491c4225bb9c483c8dcc7e8d")


def main() -> None:
    connection = sqlite3.connect(OMS_DB)
    connection.row_factory = sqlite3.Row
    orphans: list[tuple[str, int]] = []
    for table in [
        str(r[0])
        for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    ]:
        columns = [str(c[1]) for c in connection.execute(f"PRAGMA table_info('{table}')")]
        if "account_id" not in columns:
            continue
        count = connection.execute(
            f"SELECT COUNT(*) FROM '{table}' WHERE account_id IN (?,?)", IDS
        ).fetchone()[0]
        if count:
            orphans.append((table, int(count)))
    print("orphans:", orphans or "none")
    print(
        "accounts:",
        [(r["name"], r["kind"]) for r in connection.execute("SELECT name, kind FROM accounts")],
    )
    print("orders:", connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0])
    print("fills:", connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0])
    print("ledger:", connection.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0])
    connection.close()


if __name__ == "__main__":
    main()
