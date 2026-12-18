"""Диагностика оборота: откуда 234x и почему штраф не помогает.

Гипотезы:
  A. Политика реально меняет целевые веса каждое решение.
  B. Оборот возникает из «дрейфа весов»: цена сдвигает доли, и пересборка
     к тем же целевым весам уже стоит комиссию.
  C. Среда исполняет решения чаще, чем кажется.

Проверяем A и B одной и той же средой с постоянным действием: если оборот
падает почти до нуля, виновата политика (A); если остаётся высоким — дрейф (B).

Запуск:
    docker run --rm -v "${PWD}:/src" -v traider-pro_traider-data:/data \
      -e PYTHONPATH=/src/packages/core -e TRAIDER_DATA_DIR=/data -w /src \
      traider-python-deps:local python scripts/diagnose_turnover.py
"""

from __future__ import annotations

import numpy as np

from traider.research import graph as G
from traider.research import features as F
from traider.research import rl
from traider.research import rl_trainer as RT
from traider.research import splits as S
from traider.research.splits import PurgeRule
from traider.research import trainer as T
from traider.research import trading_rules as TR

DATASET = "ds_63aff5ef532e42059c959c5c605e5636"


def main() -> None:
    config = RT.config_from_request(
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
    features, volumes = RT.dense_arrays(panel)
    purge = PurgeRule.from_minutes(config.horizon_bars * config.interval_min)
    folds = S.make_folds(
        panel.frame.select(["ts", "instrument_id", "label_available_at"]),
        n_folds=config.n_folds,
        purge=purge,
        test_fraction=config.test_fraction,
    )
    fold = folds.folds[0]
    steps = np.asarray(panel.step_index[np.asarray(fold.validation_indices)], dtype=np.int64)
    scaled, _ = RT.normalize_features(
        panel, features, train_indices=np.asarray(fold.train_indices, dtype=np.int64)
    )
    window = RT.window_of(panel, scaled, volumes, steps)
    rules = TR.TradingRules(
        rebalance_bars=config.rebalance_bars,
        min_hold_bars=config.min_hold_bars,
        min_weight_band=config.min_weight_band,
        turnover_daily_cap=config.turnover_daily_cap,
    )
    env_cfg = RT.env_config(config, panel)
    print(f"instruments={window.prices.shape[1]} steps={window.n_steps} actions={env_cfg.n_actions}")
    print(f"bands: rebalance={rules.rebalance_bars} hold={rules.min_hold_bars} band={rules.min_weight_band}")

    def run(factory, label: str) -> None:
        env = rl.build_env(
            features=window.features,
            prices=window.prices,
            available=window.available,
            tradable=window.tradable,
            volumes=window.volumes,
            config=env_cfg,
            decision_mask=window.decision_mask,
            rules=rules,
            sessions=window.sessions,
        )
        observation, _ = env.reset(seed=7)
        terminated = False
        while not terminated:
            action = factory(observation, env)
            observation, _r, terminated, _t, _i = env.step(action)
        metrics = env.metrics()
        print(
            f"  {label:28s} turnover={float(metrics['turnover']):8.2f}x "
            f"trades={metrics['trade_count']:6d} decisions={metrics['decisions']:5d} "
            f"net={float(metrics['net_pnl_pct']) * 100:7.2f}% "
            f"fees={metrics['fees_paid']}"
        )
        return metrics

    n = env_cfg.n_actions
    print("\n--- сценарии ---")
    # B: постоянное действие, никогда не меняется.
    run(lambda obs, env: np.full(n, 0.0), "всё в деньги (action=0)")
    constant = np.full(n, 0.5)
    constant[-1] = 0.0
    run(lambda obs, env: constant, "фиксированные доли (0.5)")
    # A: случайная политика — столько же «шума», сколько у необученной сети.
    rng = np.random.default_rng(0)
    run(lambda obs, env: rng.uniform(0, 1, n), "случайная политика")

    print("\n--- масштаб награды и штрафа ---")
    env = rl.build_env(
        features=window.features,
        prices=window.prices,
        available=window.available,
        tradable=window.tradable,
        volumes=window.volumes,
        config=env_cfg,
        decision_mask=window.decision_mask,
        rules=rules,
        sessions=window.sessions,
    )
    observation, _ = env.reset(seed=7)
    terminated = False
    returns, penalties, turnover_terms = [], [], []
    while not terminated:
        observation, reward, terminated, _t, info = env.step(rng.uniform(0, 1, n))
        returns.append(float(info["net_return"]))
        penalties.append(float(info["reward_drawdown_penalty"]))
        turnover_terms.append(float(reward) - float(info["net_return"]) + float(info["reward_drawdown_penalty"]))
    print(f"  |log_return| средний       = {np.mean(np.abs(returns)):.6f}")
    print(f"  штраф за просадку средний  = {np.mean(penalties):.6f}")
    print(f"  штраф за оборот средний    = {np.mean(turnover_terms):.6f}")
    print(f"  отношение штраф/доходность = {np.mean(turnover_terms) / max(1e-12, np.mean(np.abs(returns))):.1f}x")


if __name__ == "__main__":
    main()
