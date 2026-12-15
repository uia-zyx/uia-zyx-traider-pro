"""Delete test accounts created by the acceptance smokes.

Removes accounts named ``live smoke`` / ``matrix paper`` together with every
row that references them (orders, fills, ledger, positions, snapshots, risk
events). The default «Виртуальный счёт» is never touched.

Usage (inside the running API container):

    docker compose exec -T api python /src/scripts/delete_test_accounts.py
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

OMS_DB = Path("/var/lib/traider/oms.sqlite3")
NAMES = ("live smoke", "matrix paper", "acceptance smoke")


def main() -> int:
    if not OMS_DB.exists():
        print(f"database not found: {OMS_DB}")
        return 1
    connection = sqlite3.connect(OMS_DB)
    connection.row_factory = sqlite3.Row
    try:
        accounts = connection.execute(
            f"SELECT account_id, name FROM accounts WHERE name IN ({','.join('?' * len(NAMES))})",
            NAMES,
        ).fetchall()
        if not accounts:
            print("nothing to delete: no matching test accounts")
            return 0
        ids = [str(row["account_id"]) for row in accounts]
        print("deleting accounts:")
        for row in accounts:
            print(f"  {row['account_id']} — {row['name']}")

        tables = [
            str(r[0])
            for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        placeholders = ",".join("?" * len(ids))
        removed: dict[str, int] = {}
        for table in tables:
            columns = [str(c[1]) for c in connection.execute(f"PRAGMA table_info('{table}')")]
            # `accounts` itself is removed last, so its own row count is accurate.
            if "account_id" not in columns or table == "accounts":
                continue
            cursor = connection.execute(
                f"DELETE FROM '{table}' WHERE account_id IN ({placeholders})", ids
            )
            if cursor.rowcount:
                removed[table] = cursor.rowcount
        cursor = connection.execute(
            f"DELETE FROM accounts WHERE account_id IN ({placeholders})", ids
        )
        removed["accounts"] = cursor.rowcount
        connection.commit()
        print("deleted rows:", removed)
        remaining = connection.execute("SELECT account_id, name FROM accounts").fetchall()
        print("remaining accounts:", [(r["account_id"], r["name"]) for r in remaining])
        return 0
    finally:
        connection.close()


if __name__ == "__main__":
    sys.exit(main())
