"""Почему edge-фильтр отсекает всё: разбор по бинам.

Фильтр возвращает диагностику с ожиданием по каждому квинтилю ранга. Если
`conservative_bp` для верхних бинов ниже порога, значит фильтр видит слабый
сигнал, а не сломан. Если же бины пустые или `eligibility` не наступает,
проблема в самом фильтре.

Запуск:
    docker run --rm -v "${PWD}:/src" -v traider-pro_traider-data:/data \
      -e PYTHONPATH=/src/packages/core -e TRAIDER_DATA_DIR=/data -w /src \
      traider-python-deps:local python scripts/edge_bins_check.py
"""

from __future__ import annotations

import json

import numpy as np

from traider.research import graph as G
from traider.research import splits as S
from traider.research.splits import PurgeRule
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
    print(f"train rows={train.size} calibration rows={calibration.size}")
    print(f"калибровочных шагов={len(np.unique(panel.step_index[calibration]))}")

    from traider.research import baselines as B
    from traider.research import scalers as SC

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
    model, _diag = T.fit_model(
        "Ridge", panel=panel, train_indices=train, params={}, seed=config.seed, matrix=scaled
    )
    scores = T.predict_panel("Ridge", model, panel, scaled)
    print(f"scores: std={np.nanstd(scores):.6f} min={np.nanmin(scores):.6f} max={np.nanmax(scores):.6f}")

    filtered, info = T.edge_filter(panel, scores, calibration, config)
    print("\nedge filter info:")
    print(json.dumps(info, indent=2, ensure_ascii=False))
    print(f"\nпринято ненулевых весов: {int(np.count_nonzero(filtered))} из {filtered.size}")

    costs = T.cost_model(config)
    print(f"\nпорог = cost {float(costs.round_trip_cost * 10000):.2f} + buffer 5 = "
          f"{float(costs.round_trip_cost * 10000) + 5:.2f} б.п.")


if __name__ == "__main__":
    main()
