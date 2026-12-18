"""Порог edge-фильтра: достижим ли он на внутридневном горизонте.

Все модели ранжирования дают 0 сделок не потому, что сигнала нет (spearman
0.02-0.08), а потому что фильтр требует ожидание выше издержек плюс буфер.
Вопрос: какой порог вообще достижим за горизонт удержания.

Считаем фактическое распределение доходности за h баров на реальных данных:
если 95-й процентиль ниже порога фильтра, ни одна модель не пройдёт, и это
надо показать числом, а не догадкой.

Запуск:
    docker run --rm -v "${PWD}:/src" -v traider-pro_traider-data:/data \
      -e PYTHONPATH=/src/packages/core -e TRAIDER_DATA_DIR=/data -w /src \
      traider-python-deps:local python scripts/edge_threshold_check.py
"""

from __future__ import annotations

import numpy as np

from traider.research import graph as G
from traider.research import trainer as T

DATASET = "ds_63aff5ef532e42059c959c5c605e5636"


def main() -> None:
    config = T.config_from_request(
        {
            "dataset": DATASET,
            "algorithms": ["Ridge"],
            "preset": "technical",
            "n_folds": 3,
            "horizon_bars": 8,
            "rebalance_bars": 40,
            "initial_cash": "1000000",
            "commission_bps": 2.0,
            "slippage_bps": 2.0,
        }
    )
    frame, dataset_hash, manifest = T.load_dataset_frame(config.dataset)
    config.interval_min = int(manifest.get("interval_min") or config.interval_min)
    graph = G.preset_graph(config.preset)
    config.feature_ids = list(G.assert_graph_ok(graph).feature_ids)
    panel = T.build_panel(
        frame,
        feature_ids=config.feature_ids,
        horizon_bars=config.horizon_bars,
        graph=graph,
        dataset_hash=dataset_hash,
        lots_by_instrument=T._manifest_lots(manifest),
    )
    costs = T.cost_model(config)
    cost_bps = float(costs.round_trip_cost * 10000)
    print(f"издержки round trip = {cost_bps:.2f} б.п.")
    print(f"буфер фильтра      = 5.00 б.п.")
    print(f"минимальный порог  = {cost_bps + 5:.2f} б.п. (плюс требование быть выше среднего)\n")

    prices = panel.prices
    steps = panel.step_index
    columns = panel.step_instrument
    n_steps = prices.shape[0]
    print(f"шагов={n_steps} бумаг={len(panel.instrument_ids)} горизонт={config.horizon_bars} баров")

    for horizon in (8, 20, 40):
        forward = np.full(prices.shape, np.nan)
        if horizon < prices.shape[0]:
            ratio = prices[horizon:] / prices[:-horizon]
            forward[:-horizon] = (ratio - 1.0) * 10000.0
        values = forward[np.isfinite(forward)]
        if values.size == 0:
            continue
        # Только положительная половина: фильтр покупает лидеров.
        positive = values[values > 0]
        quantiles = np.percentile(positive, [50, 75, 90, 95, 99])
        print(f"\nгоризонт {horizon} баров = {horizon * config.interval_min} мин")
        print(f"  наблюдений        {values.size}")
        print(f"  медиана           {np.median(values):8.2f} б.п.")
        print(f"  среднее           {np.mean(values):8.2f} б.п.")
        for q, value in zip((50, 75, 90, 95, 99), quantiles):
            mark = " ← проходит порог" if value > cost_bps + 5 else ""
            print(f"  {q}-й процентиль +  {value:8.2f} б.п.{mark}")
        share = float(np.mean(positive > cost_bps + 5))
        print(f"  доля ходов выше порога: {share:.2%}")

    # Сколько нужно удержание, чтобы средний ход превысил издержки.
    print("\nсредний положительный ход по горизонтам:")
    for horizon in (8, 20, 40, 60, 80, 160, 320):
        if horizon >= prices.shape[0]:
            continue
        ratio = prices[horizon:] / prices[:-horizon]
        forward = (ratio - 1.0) * 10000.0
        values = forward[np.isfinite(forward)]
        positive = values[values > 0]
        if positive.size == 0:
            continue
        mean_positive = float(np.mean(positive))
        mark = " ← выше издержек" if mean_positive > cost_bps else ""
        print(
            f"  {horizon:>3} баров ({horizon * config.interval_min:>4} мин): "
            f"средний +{mean_positive:6.2f} б.п., медиана +{np.median(positive):6.2f}{mark}"
        )


if __name__ == "__main__":
    main()
