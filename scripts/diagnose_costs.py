"""Проверка учёта издержек и полосы: где расходится арифметика.

Наблюдение: при пересмотре раз в 80 баров оборот 22x, но разница между 0 и
7 б.п. составила всего 1.1% вместо ожидаемых ~15%. Здесь три проверки:
  1. платится ли комиссия на продаже так же, как на покупке;
  2. сколько изменений реально отсекает полоса;
  3. сходится ли `fees_paid` с оборотом × ставка.
"""

from __future__ import annotations

import numpy as np

from traider.research import fees as FEES
from traider.research import graph as G
from traider.research import rl
from traider.research import rl_trainer as RT
from traider.research import splits as S
from traider.research.splits import PurgeRule
from traider.research import trainer as T
from traider.research import trading_rules as TR

DATASET = "ds_63aff5ef532e42059c959c5c605e5636"


def main() -> None:
    print("=== профиль издержек по умолчанию")
    profile = FEES.symmetric_profile(commission_bps=5.0, slippage_bps=2.0)
    print(f"buy={profile.buy_bps} sell={profile.sell_bps} "
          f"slippage_buy={profile.slippage_buy_bps} slippage_sell={profile.slippage_sell_bps} "
          f"round_trip_cost={profile.round_trip_cost}")
    print(f"status={getattr(profile, 'status', '—')}")

    config = RT.config_from_request(
        {
            "dataset": DATASET,
            "algorithm": "PPO",
            "preset": "technical",
            "n_folds": 3,
            "total_timesteps": 512,
            "horizon_bars": 8,
            "rebalance_bars": 40,
            "research_preset": "control",
        }
    )
    print("\n=== конфиг после запроса")
    print(f"commission_bps={config.commission_bps} slippage_bps={config.slippage_bps}")
    if config.fee_profile is not None:
        print(f"profile buy={config.fee_profile.buy_bps} sell={config.fee_profile.sell_bps} "
              f"round_trip_cost={config.fee_profile.round_trip_cost}")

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
    scaled, _ = RT.normalize_features(
        panel, features, train_indices=np.asarray(folds.folds[0].train_indices, dtype=np.int64)
    )
    steps = np.asarray(panel.step_index[np.asarray(folds.folds[0].validation_indices)], dtype=np.int64)
    window = RT.window_of(panel, scaled, volumes, steps)
    n_inst = window.prices.shape[1]

    for band, rebalance in ((0.025, 40), (0.05, 40), (0.10, 40), (0.025, 80)):
        for commission in (0.0, 5.0):
            cfg = RT.config_from_request(
                {
                    "dataset": DATASET,
                    "algorithm": "PPO",
                    "preset": "technical",
                    "n_folds": 3,
                    "total_timesteps": 512,
                    "horizon_bars": max(8, rebalance),
                    "rebalance_bars": rebalance,
                    "commission_bps": commission,
                    "research_preset": None,
                }
            )
            cfg.commission_bps = commission
            cfg.slippage_bps = 2.0
            rules = TR.TradingRules(
                rebalance_bars=rebalance,
                min_hold_bars=rebalance,
                min_weight_band=band,
                turnover_daily_cap=10.0,
            )
            env = rl.build_env(
                features=window.features,
                prices=window.prices,
                available=window.available,
                tradable=window.tradable,
                volumes=window.volumes,
                config=RT.env_config(cfg, panel),
                decision_mask=window.decision_mask,
                rules=rules,
                sessions=window.sessions,
            )
            target = np.zeros(env.config.n_actions)
            target[:n_inst] = 0.09
            observation, _ = env.reset(seed=11)
            terminated = False
            while not terminated:
                observation, _r, terminated, _t, _i = env.step(target)
            m = env.metrics()
            turnover = float(m["turnover"])
            fees = float(m["fees_paid"])
            implied = turnover * 1_000_000 * 7e-4 / 2  # только в одну сторону
            gate = m["trading_rules"]
            print(
                f"band={band:.3f} reb={rebalance:>3} comm={commission:>4.1f} "
                f"turnover={turnover:7.2f}x fees={fees:10.1f} "
                f"net={float(m['net_pnl_pct']) * 100:7.2f}% "
                f"band_skip={gate['changes_skipped_band']:5d} "
                f"trades={m['trade_count']:5d}"
            )


if __name__ == "__main__":
    main()
