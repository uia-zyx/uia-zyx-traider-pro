"""Build a dataset manifest from history that is already stored.

A ``data_sync`` job is capped at 366 days per run on purpose: one click must not
turn into an unbounded download. Long research windows are therefore filled by
several monthly jobs, and afterwards the question "what is actually in the store
for this window" needs an answer that is *measured*, not requested.

This script writes exactly that manifest: it verifies the window against the
Parquet store through the same reader the trainer uses, records the real bar
count and first/last timestamp, and refuses to invent anything. It performs no
network access.

Usage::

    python scripts/build_dataset_from_store.py \
        --name "MOEX 20 бумаг · 30 месяцев" \
        --interval 15 --start 2024-05-01 --end 2026-11-30 \
        --instrument inst_aaa --instrument inst_bbb

Exit code is 1 when the window holds no bars, so a broken pipeline fails loudly
instead of producing an empty dataset.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True, help="Название набора")
    parser.add_argument("--interval", type=int, default=15, help="Интервал, минуты")
    parser.add_argument("--start", required=True, help="Начало окна, YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="Конец окна, YYYY-MM-DD")
    parser.add_argument(
        "--instrument",
        action="append",
        default=[],
        dest="instruments",
        help="Идентификатор инструмента (можно повторять)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if not args.instruments:
        print("нужен хотя бы один --instrument", file=sys.stderr)
        return 2
    start_day = date.fromisoformat(args.start)
    end_day = date.fromisoformat(args.end)
    if start_day > end_day:
        print("начало позже конца", file=sys.stderr)
        return 2

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages" / "core"))

    from traider.db import get_databases
    from traider.ids import new_id
    from traider.market.sync import _measure_window
    from traider.timeutil import to_iso, utc_now

    databases = get_databases()
    for database in databases.all():
        database.initialize()

    instruments = list(dict.fromkeys(args.instruments))
    bars, first_ts, last_ts = _measure_window(
        instruments=instruments,
        interval_min=args.interval,
        start_day=start_day,
        end_day=end_day,
    )
    if bars == 0:
        print(
            "в хранилище нет баров за это окно: сначала загрузите историю",
            file=sys.stderr,
        )
        return 1

    manifest_id = new_id("ds")
    now = to_iso(utc_now())
    databases.models.execute(
        """
        INSERT INTO dataset_manifests(
            manifest_id, name, symbol, source, interval_min, start_at, end_at,
            instruments, bar_count, content_hash, quality, coverage,
            availability, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            manifest_id,
            args.name,
            instruments[0] if len(instruments) == 1 else "",
            "moex-iss",
            args.interval,
            f"{start_day.isoformat()}T00:00:00Z",
            f"{end_day.isoformat()}T23:59:59Z",
            json.dumps(instruments),
            int(bars),
            "",
            json.dumps(
                {
                    "status": "measured_from_store",
                    "note": "манифест измерен по уже сохранённой истории",
                }
            ),
            json.dumps({}),
            "verified",
            now,
            now,
        ),
    )
    print(
        json.dumps(
            {
                "manifest_id": manifest_id,
                "name": args.name,
                "interval_min": args.interval,
                "instruments": len(instruments),
                "bar_count": int(bars),
                "first_ts": first_ts,
                "last_ts": last_ts,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
