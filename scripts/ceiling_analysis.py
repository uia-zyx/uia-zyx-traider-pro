"""Потолок доходности: что достижимо на этих данных физически.

Три уровня:
  1. оракул — покупать каждую бумагу ровно перед её ростом (невозможно, но это
     верхняя граница для long-only);
  2. реалистичный моментум с редким пересмотром (то, что доступно);
  3. равновесный buy&hold (то, что даёт рынок).

Если даже оракул не даёт +10%/мес, требование невыполнимо в принципе, и это
надо показать числами, а не объяснять словами.

Запуск:
    docker run --rm -v "${PWD}:/src" -v traider-pro_traider-data:/data \
      -e PYTHONPATH=/src/packages/core -e TRAIDER_DATA_DIR=/data -w /src \
      traider-python-deps:local python scripts/ceiling_analysis.py
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import numpy as np
import polars as pl

from traider.research import trainer as T

DATASET = "ds_63aff5ef532e42059c959c5c605e5636"


def main() -> None:
    frame, dataset_hash, manifest = T.load_dataset_frame(DATASET)
    print(f"dataset={dataset_hash[:12]} bars={frame.height} interval={manifest.get('interval_min')}")

    frame = frame.sort("ts").with_columns(pl.col("ts").dt.truncate("1mo").alias("month"))
    per_instrument: dict[str, dict[str, float]] = {}
    month_set: set[str] = set()
    for (month, instrument), group in frame.group_by(["month", "instrument_id"], maintain_order=True):
        if group.height < 50:
            continue
        first = float(group["close"][0])
        last = float(group["close"][-1])
        if first <= 0:
            continue
        key = str(month)[:7]
        per_instrument.setdefault(instrument, {})[key] = last / first - 1.0
        month_set.add(key)
    keys = sorted(month_set)
    instruments = sorted(per_instrument)
    matrix = np.full((len(keys), len(instruments)), np.nan)
    for row, key in enumerate(keys):
        for column, instrument in enumerate(instruments):
            matrix[row, column] = per_instrument[instrument].get(key, np.nan)

    print(f"месяцев={len(keys)} бумаг={len(instruments)}\n")

    def compound(series: np.ndarray) -> float:
        values = series[np.isfinite(series)]
        if values.size == 0:
            return 0.0
        return float(np.prod(1.0 + values) - 1.0) * 100

    # 1. Оракул: каждый месяц держим k лучших бумаг (идеальное знание будущего).
    print("уровень 1 — оракул (идеальное знание, невозможно на практике):")
    for k in (1, 3, 5):
        monthly = []
        for row in range(matrix.shape[0]):
            vals = matrix[row][np.isfinite(matrix[row])]
            if vals.size < k:
                continue
            monthly.append(float(np.mean(np.sort(vals)[-k:])))
        total = compound(np.array(monthly))
        per_month = ((1 + total / 100) ** (1 / max(1, len(monthly))) - 1) * 100
        print(f"   top-{k}: всего {total:+.1f}% за {len(monthly)} мес = {per_month:+.1f}%/мес")

    # 2. Моментум: держим k лучших по прошлому месяцу, пересмотр раз в месяц.
    print("\nуровень 2 — моментум (прошлый месяц предсказывает следующий):")
    for k in (1, 3, 5):
        monthly = []
        for row in range(1, matrix.shape[0]):
            prev = matrix[row - 1]
            cur = matrix[row]
            mask = np.isfinite(prev) & np.isfinite(cur)
            if mask.sum() < k:
                continue
            idx = np.argsort(np.where(mask, prev, -np.inf))[-k:]
            monthly.append(float(np.mean(cur[idx])))
        total = compound(np.array(monthly))
        per_month = ((1 + total / 100) ** (1 / max(1, len(monthly))) - 1) * 100
        print(f"   top-{k}: всего {total:+.1f}% за {len(monthly)} мес = {per_month:+.1f}%/мес")

    # 3. Рынок.
    print("\nуровень 3 — равновесный buy&hold (все бумаги поровну):")
    monthly = [float(np.nanmean(matrix[row])) for row in range(matrix.shape[0])]
    total = compound(np.array(monthly))
    per_month = ((1 + total / 100) ** (1 / max(1, len(monthly))) - 1) * 100
    print(f"   поровну: всего {total:+.1f}% за {len(monthly)} мес = {per_month:+.1f}%/мес")

    # 4. Сколько месяцев из 12 давали +10% и +20%.
    print("\nсколько месяцев в году давали нужный уровень (равновесный портфель):")
    for target in (0, 5, 10, 20):
        share = sum(1 for value in monthly if value * 100 >= target) / len(monthly)
        print(f"   ≥ {target:>2}%/мес: {share:.0%} месяцев")

    # 5. Что нужно, чтобы +10-20%/мес после издержек.
    print("\nтребование +10-20%/мес в годовых:")
    for target in (10, 20):
        print(f"   +{target}%/мес = {((1 + target / 100) ** 12 - 1) * 100:.0f}% годовых")

    out = {
        "dataset_hash": dataset_hash,
        "months": len(keys),
        "instruments": len(instruments),
        "monthly_market_median": monthly,
    }
    Path("docs/ceiling-analysis.json").write_text(
        json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print("\nзаписано: docs/ceiling-analysis.json")


if __name__ == "__main__":
    main()
