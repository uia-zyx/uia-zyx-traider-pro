"""Обучение PPO / SAC / TD3 на реальной истории MOEX с полным логом.

Зачем отдельный скрипт. Задача не «сравнить алгоритмы», а понять, **на чём
ломается** обучение: сколько шагов реально прошло, сколько раз проверялась
валидация, как менялись доходность, оборот и издержки от проверки к проверке.
Без этого лога красный результат неотличим от сломанного окружения.

Запуск (данные лежат в docker-томе):

    docker run --rm -v "${PWD}:/src" -v traider-pro_traider-data:/data \
      -e PYTHONPATH=/src/packages/core -e TRAIDER_DATA_DIR=/data -w /src \
      traider-python-deps:local python scripts/train_rl_full.py --algorithm PPO
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np

from traider.research import graph as G
from traider.research import features as F
from traider.research import rl_trainer as RT
from traider.research import splits as S
from traider.research.splits import PurgeRule
from traider.research import trainer as T
from traider.research import trading_rules as TR


DEFAULT_DATASET = "ds_63aff5ef532e42059c959c5c605e5636"


def _fmt(value: object, digits: int = 2) -> str:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    if not np.isfinite(number):
        return "—"
    return f"{number:.{digits}f}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--algorithm", default="PPO")
    parser.add_argument("--dataset", default=DEFAULT_DATASET)
    parser.add_argument("--timesteps", type=int, default=60000)
    parser.add_argument("--folds", type=int, default=3)
    parser.add_argument("--seeds", type=int, default=1)
    parser.add_argument("--preset", default="technical")
    parser.add_argument("--horizon", type=int, default=8)
    parser.add_argument("--rebalance", type=int, default=4)
    parser.add_argument("--band", type=float, default=0.0)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    payload = {
        "dataset": args.dataset,
        "algorithm": args.algorithm,
        "preset": args.preset,
        "n_folds": args.folds,
        "seeds": args.seeds,
        "total_timesteps": args.timesteps,
        "horizon_bars": args.horizon,
        "rebalance_bars": args.rebalance,
        "research_preset": "control",
    }
    if args.band > 0:
        payload["min_weight_band"] = args.band
        payload["research_preset"] = None
    config = RT.config_from_request(payload)
    print(f"=== {config.algorithm} · dataset={config.dataset} · preset={config.preset}")
    print(
        f"folds={config.n_folds} seeds={config.seeds} "
        f"timesteps={config.total_timesteps} horizon={config.horizon_bars} "
        f"rebalance={config.rebalance_bars} fee={config.commission_bps}bps"
    )

    started = time.monotonic()
    # История уже лежит в хранилище: ``_ensure_manifest_history`` — часть
    # job-контекста и здесь не нужна. Если набор окажется пустым, падение будет
    # явным, а не замаскированным докачкой.
    frame, dataset_hash, manifest = T.load_dataset_frame(config.dataset)
    config.interval_min = int(manifest.get("interval_min") or config.interval_min)
    print(f"bars={frame.height} interval={config.interval_min}m hash={dataset_hash[:12]}")

    graph = (
        G.FeatureGraph.from_dict(config.graph)
        if config.graph
        else G.preset_graph(config.preset if config.preset in F.PRESETS else "technical")
    )
    validation = G.assert_graph_ok(graph)
    if not config.feature_ids:
        config.feature_ids = list(validation.feature_ids)
    print(f"features={len(config.feature_ids)}: {', '.join(config.feature_ids)}")

    panel = T.build_panel(
        frame,
        feature_ids=config.feature_ids,
        horizon_bars=config.horizon_bars,
        graph=graph,
        dataset_hash=dataset_hash,
        lots_by_instrument=T._manifest_lots(manifest),
        interval_min=config.interval_min,
        policy_observations_only=True,
    )
    features, volumes = RT.dense_arrays(panel)
    print(
        f"panel rows={panel.frame.height} instruments={len(panel.instrument_ids)} "
        f"steps={len(panel.steps)}"
    )

    purge = PurgeRule.from_minutes(max(1, config.horizon_bars * config.interval_min))
    fold_set = S.make_folds(
        panel.frame.select(["ts", "instrument_id", "label_available_at"]),
        n_folds=config.n_folds,
        purge=purge,
        test_fraction=config.test_fraction,
    )
    print(f"folds={len(fold_set.folds)} test_rows={len(fold_set.test_indices)}")

    outcomes: list[dict] = []
    for fold in fold_set.folds:
        for seed_offset in range(config.seeds):
            seed = config.seed + seed_offset
            print(f"\n--- фолд {fold.fold_index} seed {seed} " + "-" * 40)
            outcome = RT.run_rl_fold(
                config,
                panel=panel,
                features=features,
                volumes=volumes,
                fold=fold,
                seed=seed,
            )
            metrics = outcome["metrics"]
            print(
                f"  результат: net={_fmt(metrics.get('net_pnl_pct'))}% "
                f"dd={_fmt(metrics.get('max_drawdown'))} "
                f"turnover={_fmt(metrics.get('turnover'))}x "
                f"trades={metrics.get('trade_count')} "
                f"decisions={metrics.get('decisions')}"
            )
            print(f"  издержки: {metrics.get('fees_paid')} руб")
            log = metrics.get("training_log") or []
            if log:
                print(f"  журнал обучения ({len(log)} проверок):")
                print("    шаг    net %     dd %   оборот   сделок  лучше")
                for row in log:
                    print(
                        f"    {row.get('timesteps', 0):>6} "
                        f"{_fmt(row.get('net_pnl_pct')):>8} "
                        f"{_fmt(row.get('max_drawdown')):>7} "
                        f"{_fmt(row.get('turnover'), 1):>8} "
                        f"{row.get('trade_count', 0):>7} "
                        f"{'да' if row.get('improved') else 'нет'}"
                    )
            else:
                print("  журнал обучения: пуст (валидация не вызывалась)")
            outcomes.append(outcome)

    cv = RT.aggregate(outcomes)
    print("\n=== сводка по конфигурации")
    print(
        f"net_mean={_fmt(cv.get('net_pnl_pct_mean'))}% "
        f"net_worst={_fmt(cv.get('worst_run_net_pnl_pct'))}% "
        f"dd_worst={_fmt(cv.get('max_drawdown_worst'))} "
        f"положительных_прогонов={_fmt((cv.get('positive_fold_fraction') or 0) * 100, 0)}%"
    )
    elapsed = time.monotonic() - started
    print(f"время={elapsed / 60:.1f} мин")

    target = Path(args.out or f"docs/rl-train-{config.algorithm.lower()}.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    payload_out = {
        "algorithm": config.algorithm,
        "dataset": config.dataset,
        "dataset_hash": dataset_hash,
        "config": config.effective(),
        "cv": cv,
        "folds": [
            {key: value for key, value in item.items() if key != "adapter"}
            for item in outcomes
        ],
        "elapsed_seconds": round(elapsed, 1),
    }
    target.write_text(
        json.dumps(payload_out, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    print(f"записано: {target}")


if __name__ == "__main__":
    main()
