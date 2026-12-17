"""Диагностика рыночного режима на реальных данных MOEX.

Отвечает на один вопрос: каков был рынок в тех окнах, где модели показывают
минус. Если долгосрочный long-only портфель в этом окне падает, то «+10-20% в
месяц» для long-only системы арифметически недостижимы, и это надо показать
числами, а не словами.
"""

from __future__ import annotations

import statistics
from datetime import datetime

import polars as pl

from traider.research import trainer as T


def main() -> None:
    frame, dataset_hash, manifest = T.load_dataset_frame("ds_1f5234670858481ab96b18d75c40122a")
    print(f"dataset={dataset_hash[:12]} rows={frame.height} interval={manifest.get('interval_min')}")
    ts = frame["ts"]
    print(f"range: {ts.min()} .. {ts.max()}")

    # Помесячная доходность равновесного портфеля: медиана по бумагам.
    frame = frame.with_columns(pl.col("ts").dt.truncate("1mo").alias("month"))
    monthly: dict[str, list[float]] = {}
    for (month, instrument), group in frame.sort("ts").group_by(["month", "instrument_id"]):
        if group.height < 50:
            continue
        first = float(group["close"][0])
        last = float(group["close"][-1])
        if first <= 0:
            continue
        monthly.setdefault(str(month)[:7], []).append((last / first - 1.0) * 100.0)

    print("\nмесяц   бумаг  медиана %   среднее %  доля+ ")
    monthly_returns: list[float] = []
    for month in sorted(monthly):
        values = monthly[month]
        if len(values) < 5:
            continue
        med = statistics.median(values)
        monthly_returns.append(med)
        share = sum(1 for value in values if value > 0) / len(values)
        print(f"{month:8s} {len(values):5d}  {med:8.2f}  {statistics.fmean(values):8.2f}  {share:5.0%}")

    if monthly_returns:
        positive = sum(1 for value in monthly_returns if value > 0)
        print(
            f"\nмесяцев всего={len(monthly_returns)} положительных={positive} "
            f"медиана_по_месяцам={statistics.median(monthly_returns):.2f}%"
        )
        best = sorted(monthly_returns)[-5:]
        print(f"лучшие 5 месяцев (медиана бумаг): {[round(v, 1) for v in best]}")

    # Годовые окна: сколько месяцев подряд можно было держать long-only.
    print("\nПроверка: сколько нужно, чтобы +10-20%/мес")
    for target in (10, 20):
        compounding = (1 + target / 100) ** 12 - 1
        print(f"  +{target}%/мес = {compounding * 100:.0f}% годовых (без плеча, после издержек)")


if __name__ == "__main__":
    main()
