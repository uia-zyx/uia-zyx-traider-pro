"""Reproduce the Laboratory observation, normalization and execution path on CSV history."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import polars as pl
from memory_moex import load

from traider.research import features as F
from traider.research import graph as G
from traider.research import rl
from traider.research import rl_trainer as RT
from traider.research import trainer as T
from traider.research.trading_rules import TradingRules


def run(root, seed, budget, preset, architecture):
    dates, names, lots, raw, hashes = load(root)
    rows = []
    for day, tape in zip(dates, raw, strict=True):
        start = datetime.fromisoformat(str(day)).replace(hour=7, tzinfo=UTC)
        for t, hour in enumerate(tape):
            ts = start + timedelta(hours=t)
            for name, bar in zip(names, hour, strict=True):
                if not np.isfinite(bar).all() or bar[0] <= 0 or bar[2] <= 0 or bar[3] <= 0:
                    continue
                rows.append(
                    dict(
                        ts=ts,
                        available_at=ts + timedelta(hours=1),
                        instrument_id=name,
                        open=bar[0],
                        high=bar[1],
                        low=bar[2],
                        close=bar[3],
                        volume=bar[4],
                    )
                )
    frame = pl.DataFrame(rows)
    config = RT.config_from_request(
        dict(
            dataset="archive",
            algorithm="PPO",
            preset=preset,
            research_preset="autonomous",
            active_research=True,
            interval_min=60,
            horizon_bars=6,
            top_k=8,
            buy_bps=0,
            sell_bps=3,
            slippage_bps=2,
            max_participation=0.02,
            seed=seed,
            total_timesteps=budget,
            params=dict(architecture=architecture),
        )
    )
    panel = T.build_panel(
        frame,
        feature_ids=F.preset_features(preset),
        horizon_bars=6,
        graph=G.preset_graph(preset),
        use_cache=False,
        interval_min=60,
        lots_by_instrument=dict(zip(names, lots, strict=True)),
        policy_observations_only=True,
    )
    dates_by_step = np.array([p.date().isoformat() for p in panel.steps])
    val, test = np.searchsorted(dates_by_step, ["2026-02", "2026-03"])
    features, volumes = RT.dense_arrays(panel)
    norm, stats = RT.normalize_features(panel, features, train_indices=np.flatnonzero(panel.step_index < val))
    env_config = RT.env_config(config, panel)
    from dataclasses import replace

    rules = TradingRules(rebalance_bars=1, min_hold_bars=0, min_weight_band=0, turnover_daily_cap=0)

    def env(start, end, slip=2, latency=1):
        window = RT.window_of(panel, norm, volumes, np.arange(start, end))
        return RT._env(
            window,
            replace(
                env_config, slippage_bps=slip, slippage_sell_bps=slip, fee_profile=None, latency_steps=latency
            ),
            rules,
        )

    model = rl.PolicyAdapter("PPO", params={"n_steps": 256, "batch_size": 64, "n_epochs": 4})
    model.fit(env(0, val), total_timesteps=budget, seed=seed, eval_env=env(val, test))

    def report(target):
        metrics = rl.evaluate_policy(model, target, seed=seed)
        metrics.pop("fills", None)
        return metrics

    return dict(
        seed=seed,
        preset=preset,
        architecture=architecture,
        budget=budget,
        hashes=hashes,
        train=[dates_by_step[0], dates_by_step[val - 1]],
        validation=[dates_by_step[val], dates_by_step[test - 1]],
        test=[dates_by_step[test], dates_by_step[-1]],
        features=panel.feature_ids,
        active_features=[name for name, keep in zip(panel.feature_ids, stats["keep"], strict=True) if keep],
        validation_metrics=report(env(val, test)),
        metrics=report(env(test, len(dates_by_step))),
        stress=report(env(test, len(dates_by_step), 4)),
        delay=report(env(test, len(dates_by_step), 2, 2)),
        diagnostics=model.diagnostics,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--steps", type=int, default=4096)
    parser.add_argument("--preset", default="adaptive")
    parser.add_argument("--architecture", default="categorical")
    args = parser.parse_args()
    print(
        json.dumps(
            run(args.archive, args.seed, args.steps, args.preset, args.architecture),
            allow_nan=False,
            default=str,
        )
    )
