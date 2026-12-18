"""Ранжирующие модели: честная проверка при редком пересмотре.

Вопрос не «какая модель красивее», а «есть ли режим, где после издержек
остаётся плюс». Оборот — главный убийца: при пересмотре каждые 4 бара система
платит 14 б.п. на круг, и никакая модель этого не отбивает.

Проверяем ту же гипотезу на всех моделях ранжирования в одном проходе:
одинаковые фолды, одинаковые издержки, одинаковые правила. Разница только в
модели.

Запуск:
    docker run --rm -v "${PWD}:/src" -v traider-pro_traider-data:/data \
      -e PYTHONPATH=/src/packages/core -e TRAIDER_DATA_DIR=/data -w /src \
      traider-python-deps:local python scripts/ranking_models_check.py
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from traider.research import graph as G
from traider.research import registry
from traider.research import splits as S
from traider.research.splits import PurgeRule
from traider.research import trainer as T

DATASET = "ds_63aff5ef532e42059c959c5c605e5636"

MODELS = (
    "Ridge",
    "ElasticNet",
    "Huber",
    "Quantile",
    "RandomForest",
    "ExtraTrees",
    "HistGradientBoosting",
    "LightGBM",
    "CatBoost",
    "Momentum",
    "MeanReversion",
)


def build(rebalance: int, band: float, commission: float = 2.0) -> dict:
    payload = {
        "dataset": DATASET,
        "algorithms": ["Ridge"],
        "preset": "technical",
        "n_folds": 3,
        "horizon_bars": 8,
        "rebalance_bars": rebalance,
        "top_k": 5,
        "initial_cash": "1000000",
        "commission_bps": commission,
        "slippage_bps": 2.0,
        "min_weight_band": band,
    }
    config = T.config_from_request(payload)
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
    return {"config": config, "panel": panel, "folds": folds, "hash": dataset_hash}


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="")
    parser.add_argument("--rebalance", type=int, default=40)
    parser.add_argument("--band", type=float, default=0.06)
    parser.add_argument("--commission", type=float, default=2.0)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    rebalance = args.rebalance
    band = args.band
    models = tuple(item for item in MODELS if item == args.model) if args.model else MODELS
    if args.model and not models:
        raise SystemExit(f"неизвестная модель {args.model!r}; доступны: {', '.join(MODELS)}")
    print(f"dataset={DATASET} пересмотр={rebalance} полоса={band} издержки={args.commission}бп")
    state = build(rebalance, band, args.commission)
    panel = state["panel"]
    config = state["config"]
    folds = state["folds"]
    print(f"bars={panel.frame.height} instruments={len(panel.instrument_ids)} steps={len(panel.steps)}")

    report: list[dict] = []
    print(f"\n{'модель':22s} {'net %':>8} {'dd %':>8} {'оборот':>9} {'сделок':>8} {'spearman':>9}")
    for algorithm in models:
        spec = registry.get_algorithm(algorithm)
        if spec is None or spec.status != "available":
            print(f"{algorithm:22s}  недоступна")
            continue
        nets, dds, turnovers, trades, spearmans = [], [], [], [], []
        try:
            for fold in folds.folds:
                outcome = T.run_fold(
                    algorithm,
                    panel=panel,
                    fold=fold,
                    config=config,
                    dataset_hash=state["hash"],
                    graph_hash="",
                )
                metrics = outcome.metrics
                nets.append(float(metrics.get("net_pnl_pct") or 0.0))
                dds.append(float(metrics.get("max_drawdown") or 0.0))
                turnovers.append(float(metrics.get("turnover") or 0.0))
                trades.append(int(metrics.get("trade_count") or 0))
                spearmans.append(float(metrics.get("spearman") or 0.0))
        except Exception as error:  # noqa: BLE001 - одна модель не должна рушить отчёт
            print(f"{algorithm:22s}  ошибка: {type(error).__name__}: {error}")
            report.append({"algorithm": algorithm, "error": f"{type(error).__name__}: {error}"})
            continue
        row = {
            "algorithm": algorithm,
            "net_pnl_pct_mean": round(float(np.mean(nets)) * 100, 3),
            "net_pnl_pct_worst": round(float(np.min(nets)) * 100, 3),
            "max_drawdown_worst": round(float(np.min(dds)) * 100, 3),
            "turnover_mean": round(float(np.mean(turnovers)), 2),
            "trade_count_mean": int(np.mean(trades)),
            "spearman_mean": round(float(np.mean(spearmans)), 4),
            "positive_folds": int(sum(1 for value in nets if value > 0)),
            "fold_count": len(nets),
        }
        print(
            f"{algorithm:22s} {row['net_pnl_pct_mean']:8.2f} {row['max_drawdown_worst']:8.2f} "
            f"{row['turnover_mean']:9.2f} {row['trade_count_mean']:8d} {row['spearman_mean']:9.4f}"
        )
        report.append(row)

    target = Path(args.out or "docs/ranking-models-check.json")
    target.write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\nзаписано: {target}")


if __name__ == "__main__":
    main()
