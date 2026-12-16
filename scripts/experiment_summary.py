"""Summarise the newest experiment from the local database.

Reads ``experiments.metrics`` (the authoritative snapshot written by the trainer)
and prints the facts the final report needs: dates, capital, net result,
drawdown, turnover, costs, benchmarks, stress rows, causality and the gate.

Read-only: it never writes to the data directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path


def main() -> int:
    root = Path(os.environ.get("TRAIDER_DATA_DIR", "var"))
    db_path = root / "models.sqlite3"
    if not db_path.exists():
        print(f"нет базы моделей: {db_path}", file=sys.stderr)
        return 1
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    row = connection.execute(
        "SELECT experiment_id, status, dataset, algorithm, created_at, metrics"
        " FROM experiments ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    if row is None:
        print("экспериментов нет", file=sys.stderr)
        return 1
    raw = row["metrics"] or "{}"
    payload = json.loads(raw)
    test = payload.get("test") or {}
    metrics = test.get("metrics") or {}
    summary = {
        "experiment_id": row["experiment_id"],
        "status": row["status"],
        "dataset": row["dataset"],
        "algorithm": row["algorithm"],
        "created_at": row["created_at"],
        "metrics_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        "test_available": bool(test.get("available")),
        "test": {
            key: metrics.get(key)
            for key in (
                "initial_cash",
                "final_equity",
                "net_pnl",
                "net_pnl_pct",
                "max_drawdown",
                "turnover",
                "trade_count",
                "skipped_count",
                "fill_rate",
                "fees_paid",
                "realized_pnl",
                "unrealized_pnl",
                "spearman",
                "n_test",
            )
        },
        "stress": [
            {
                "scenario_id": item.get("scenario_id"),
                "label": item.get("label"),
                "net_pnl_pct": item.get("net_pnl_pct"),
                "passed": item.get("passed"),
                "status": item.get("status"),
            }
            for item in (test.get("stress") or [])
        ],
        "benchmarks": {
            name: {
                "net_pnl_pct": (body or {}).get("net_pnl_pct"),
                "max_drawdown": (body or {}).get("max_drawdown"),
                "trade_count": (body or {}).get("trade_count"),
            }
            for name, body in (payload.get("benchmarks") or {}).items()
        },
        "cv": {
            key: (payload.get("cv") or {}).get(key)
            for key in (
                "fold_count",
                "net_pnl_pct_mean",
                "net_pnl_pct_std",
                "max_drawdown",
                "turnover_mean",
                "trade_count",
            )
        },
        "causality": {
            "pass_count": (payload.get("causality") or {}).get("pass_count"),
            "fail_count": (payload.get("causality") or {}).get("fail_count"),
        },
        "warnings": payload.get("warnings") or [],
        "models": payload.get("models") or [],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
