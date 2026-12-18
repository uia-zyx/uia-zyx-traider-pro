"""Согласованность направления: score выше — доходность выше?

Spearman по меткам положителен (0.03–0.08), а верхние бины edge-фильтра
показывают минус. Это либо разные определения горизонта, либо перевёрнутый
ранг. Проверяем напрямую: берём форвардную доходность ровно тем же способом,
что и фильтр, и считаем корреляцию с score и доходность верхнего квинтиля.

Запуск:
    docker run --rm -v "${PWD}:/src" -v traider-pro_traider-data:/data \
      -e PYTHONPATH=/src/packages/core -e TRAIDER_DATA_DIR=/data -w /src \
      traider-python-deps:local python scripts/signal_direction_check.py
"""

from __future__ import annotations

import numpy as np

from traider.research import graph as G
from traider.research import scalers as SC
from traider.research import splits as S
from traider.research.splits import PurgeRule
from traider.research import trainer as T

DATASET = "ds_63aff5ef532e42059c959c5c605e5636"


def spearman(a: np.ndarray, b: np.ndarray) -> float:
    if a.size < 3:
        return 0.0
    ra = np.argsort(np.argsort(a))
    rb = np.argsort(np.argsort(b))
    ra = ra - ra.mean()
    rb = rb - rb.mean()
    denom = float(np.sqrt((ra @ ra) * (rb @ rb)))
    return float(ra @ rb / denom) if denom > 0 else 0.0


def main() -> None:
    config = T.config_from_request(
        {
            "dataset": DATASET,
            "algorithms": ["Ridge"],
            "preset": "technical",
            "n_folds": 3,
            "horizon_bars": 8,
            "rebalance_bars": 40,
            "top_k": 5,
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
    purge = PurgeRule.from_minutes(config.horizon_bars * config.interval_min)
    folds = S.make_folds(
        panel.frame.select(["ts", "instrument_id", "label_available_at"]),
        n_folds=config.n_folds,
        purge=purge,
        test_fraction=config.test_fraction,
    )
    fold = folds.folds[0]
    train = np.asarray(list(fold.train_indices), dtype=np.int64)
    train, calibration = T.calibration_split(panel, train)
    state = SC.fit_for_fold(
        matrix=panel.matrix,
        train_indices=train,
        feature_ids=panel.feature_ids,
        fold=str(fold.fold_index),
        kind=config.normalization,
        dataset_hash=dataset_hash,
        graph_hash="",
        persist=False,
    )
    scaled = state.transform(panel.matrix)
    model, _ = T.fit_model(
        "Ridge", panel=panel, train_indices=train, params={}, seed=config.seed, matrix=scaled
    )
    scores = T.predict_panel("Ridge", model, panel, scaled)

    horizon = int(config.horizon_bars)
    latency = int(T.cost_model(config).latency_steps)
    prices = panel.prices
    n_steps = prices.shape[0]

    # Форвардная доходность ровно как в edge.estimate: вход t+latency, выход t+latency+horizon.
    rows = np.asarray(calibration, dtype=np.int64)
    t = panel.step_index[rows]
    j = panel.step_instrument[rows]
    start = t + latency
    end = t + latency + horizon
    keep = (end < n_steps) & np.isfinite(t) & (scores[rows] != 0)
    rows, t, j, start, end = rows[keep], t[keep], j[keep], start[keep], end[keep]
    a = prices[start, j]
    b = prices[end, j]
    ok = np.isfinite(a) & np.isfinite(b) & (a > 0) & (b > 0)
    rows, a, b, t, j = rows[ok], a[ok], b[ok], t[ok], j[ok]
    forward = (b / a - 1.0) * 10000.0
    s = scores[rows]
    labels = panel.labels[rows]

    print(f"калибровочных наблюдений с форвардом: {forward.size}")
    print(f"spearman(score, label)   = {spearman(s, labels):+.4f}")
    print(f"spearman(score, forward) = {spearman(s, forward):+.4f}")
    print(f"форвард: среднее {forward.mean():+.2f} б.п., медиана {np.median(forward):+.2f} б.п.")

    # Квинтили по score внутри каждого шага: так же, как считает фильтр.
    order = np.lexsort((s, t))
    t_sorted = t[order]
    s_sorted = s[order]
    f_sorted = forward[order]
    bounds = np.r_[0, np.flatnonzero(np.diff(t_sorted)) + 1, t_sorted.size]
    buckets: list[list[float]] = [[] for _ in range(5)]
    for left, right in zip(bounds[:-1], bounds[1:]):
        if right - left < 5:
            continue
        count = right - left
        for index in range(count):
            rank = index / max(1, count)
            buckets[min(4, int(rank * 5))].append(f_sorted[left + index])
    print("\nквинтиль score → средняя форвардная доходность:")
    for group, values in enumerate(buckets):
        if not values:
            print(f"  {group}: пусто")
            continue
        print(
            f"  {group}: {np.mean(values):+8.2f} б.п.  "
            f"(наблюдений {len(values)}, медиана {np.median(values):+.2f})"
        )

    # Топ-5 бумаг на каждом шаге: что реально купила бы стратегия (по score).
    picks: list[float] = []
    for left, right in zip(bounds[:-1], bounds[1:]):
        if right - left < 5:
            continue
        segment = np.arange(left, right)
        top = segment[np.argsort(s_sorted[segment])[-5:]]
        picks.extend(f_sorted[top].tolist())
    if picks:
        print(
            f"\nтоп-5 по score: среднее {np.mean(picks):+.2f} б.п. "
            f"на сделку (медиана {np.median(picks):+.2f})"
        )
        print(f"издержки: {float(T.cost_model(config).round_trip_cost * 10000):.2f} б.п.")
        # Для сравнения: предел при идеальном знании будущего.
        oracle: list[float] = []
        for left, right in zip(bounds[:-1], bounds[1:]):
            if right - left < 5:
                continue
            segment = np.arange(left, right)
            best = segment[np.argsort(f_sorted[segment])[-5:]]
            oracle.extend(f_sorted[best].tolist())
        print(f"оракул (топ-5 по факту): {np.mean(oracle):+.2f} б.п. — недостижим, для масштаба")


if __name__ == "__main__":
    main()
