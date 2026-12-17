"""Честный предел: что даёт система при разной частоте пересмотра и издержках.

Задача — не подобрать красивое число, а найти границу, за которой торговля
перестаёт съедать сама себя. Оборот здесь структурный: он растёт от дрейфа
весов между пересмотрами, поэтому частота пересмотра и есть главный рычаг.

Сценарии:
  * пересмотр каждые N баров (4 / 8 / 20 / 40 / 80);
  * издержки 0 и 7 б.п. round trip;
  * полоса пропуска как в пресете.

Запуск:
    docker run --rm -v "${PWD}:/src" -v traider-pro_traider-data:/data \
      -e PYTHONPATH=/src/packages/core -e TRAIDER_DATA_DIR=/data -w /src \
      traider-python-deps:local python scripts/turnover_frontier.py
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from traider.research import features as F
from traider.research import graph as G
from traider.research import rl
from traider.research import rl_trainer as RT
from traider.research import splits as S
from traider.research.splits import PurgeRule
from traider.research import trainer as T
from traider.research import trading_rules as TR

DATASET = "ds_63aff5ef532e42059c959c5c605e5636"


def _buy_and_hold(window, config) -> dict:
    """Равновесный портфель, купленный один раз: что даёт сам рынок."""
    env_cfg = RT.env_config(config, None) if False else None
    return {}


def main() -> None:
    base = RT.config_from_request(
        {
            "dataset": DATASET,
            "algorithm": "PPO",
            "preset": "technical",
            "n_folds": 3,
            "total_timesteps": 512,
            "horizon_bars": 8,
            "rebalance_bars": 4,
            "research_preset": "control",
        }
    )
    frame, dataset_hash, manifest = T.load_dataset_frame(base.dataset)
    base.interval_min = int(manifest.get("interval_min") or base.interval_min)
    graph = G.preset_graph(base.preset)
    base.feature_ids = list(G.assert_graph_ok(graph).feature_ids)
    panel = T.build_panel(
        frame,
        feature_ids=base.feature_ids,
        horizon_bars=base.horizon_bars,
        graph=graph,
        dataset_hash=dataset_hash,
        lots_by_instrument=T._manifest_lots(manifest),
    )
    features, volumes = RT.dense_arrays(panel)
    purge = PurgeRule.from_minutes(base.horizon_bars * base.interval_min)
    folds = S.make_folds(
        panel.frame.select(["ts", "instrument_id", "label_available_at"]),
        n_folds=base.n_folds,
        purge=purge,
        test_fraction=base.test_fraction,
    )
    scaled, _ = RT.normalize_features(
        panel, features, train_indices=np.asarray(folds.folds[0].train_indices, dtype=np.int64)
    )

    rows: list[dict] = []
    print(f"dataset={dataset_hash[:12]} bars={frame.height} interval={base.interval_min}m")
    print("\n рынок (равные доли, куплено один раз, одна покупка):")
    eval_steps = np.asarray(panel.step_index[np.asarray(folds.folds[0].validation_indices)], dtype=np.int64)
    window = RT.window_of(panel, scaled, volumes, eval_steps)
    n_inst = window.prices.shape[1]
    valid = window.prices > 0
    first = np.where(valid.any(axis=0), [window.prices[np.argmax(valid[:, i]), i] for i in range(n_inst)], np.nan)
    last = np.array([window.prices[-1, i] if valid[-1, i] else np.nan for i in range(n_inst)])
    asset_returns = last / first - 1.0
    asset_returns = asset_returns[np.isfinite(asset_returns)]
    equal = float(np.nanmean(asset_returns)) * 100
    print(f"   равновесный buy&hold за окно: {equal:+.2f}%  бумаг={asset_returns.size}")
    print(f"   лучшая бумага {np.nanmax(asset_returns) * 100:+.2f}%, худшая {np.nanmin(asset_returns) * 100:+.2f}%")

    print("\n горизонт пересмотра × издержки:")
    print("   пересмотр  издержки  оборот    net %     dd %   сделок")
    for rebalance in (4, 8, 20, 40, 80):
        for commission, label in ((0.0, "0"), (5.0, "7bps")):
            config = RT.config_from_request(
                {
                    "dataset": DATASET,
                    "algorithm": "PPO",
                    "preset": "technical",
                    "n_folds": 3,
                    "total_timesteps": 512,
                    "horizon_bars": max(8, rebalance),
                    "rebalance_bars": rebalance,
                    "commission_bps": commission,
                    "research_preset": "control" if rebalance <= 4 else None,
                }
            )
            config.max_position_weight = 0.12
            config.max_gross_exposure = 0.70
            config.max_positions = 8
            rules = TR.TradingRules(
                rebalance_bars=rebalance,
                min_hold_bars=rebalance,
                min_weight_band=config.min_weight_band,
                turnover_daily_cap=10.0,
            )
            env = rl.build_env(
                features=window.features,
                prices=window.prices,
                available=window.available,
                tradable=window.tradable,
                volumes=window.volumes,
                config=RT.env_config(config, panel),
                decision_mask=window.decision_mask,
                rules=rules,
                sessions=window.sessions,
            )
            # Равновесная целевая политика: покупает и держит, не гадает.
            target = np.zeros(env.config.n_actions)
            target[:n_inst] = 0.09
            observation, _ = env.reset(seed=11)
            terminated = False
            while not terminated:
                observation, _r, terminated, _t, _i = env.step(target)
            metrics = env.metrics()
            rows.append(
                {
                    "rebalance_bars": rebalance,
                    "commission_bps": commission,
                    "turnover": float(metrics["turnover"]),
                    "net_pnl_pct": float(metrics["net_pnl_pct"]),
                    "max_drawdown": float(metrics["max_drawdown"]),
                    "trade_count": int(metrics["trade_count"]),
                }
            )
            print(
                f"   {rebalance:>8}  {label:>7}  {float(metrics['turnover']):7.2f}x "
                f"{float(metrics['net_pnl_pct']) * 100:8.2f} "
                f"{float(metrics['max_drawdown']) * 100:7.2f} {int(metrics['trade_count']):7d}"
            )

    target_path = Path("docs/turnover-frontier.json")
    target_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    print(f"\nзаписано: {target_path}")


if __name__ == "__main__":
    main()
