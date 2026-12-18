"""Standalone portfolio PPO on the same hourly MOEX archive."""

import argparse
import json
from pathlib import Path

import numpy as np
from memory_moex import load

from traider.research import rl
from traider.research.trading_rules import TradingRules


def market_features(raw):
    o, h, low, c, volume = raw.transpose(2, 0, 1)
    valid = np.isfinite(raw).all(-1) & (o > 0) & (c > 0) & (low > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        previous = np.concatenate((o[:1], c[:-1]))
        features = [
            (c / o - 1),
            (c / previous - 1),
            (h - low) / o,
            (h - np.maximum(o, c)) / o,
            (np.minimum(o, c) - low) / o,
            (c - low) / np.maximum(h - low, o * 1e-6),
            np.log1p(volume),
        ]
        for lag in (3, 6, 12):
            prior = np.concatenate((np.full_like(c[:lag], np.nan), c[:-lag]))
            features.append(c / prior - 1)
    return np.nan_to_num(np.stack(features, -1), nan=0.0, posinf=0.0, neginf=0.0), valid


def run(root, seed, budget, architecture):
    dates, names, lots, raw, hashes = load(root)
    val, test = np.searchsorted(dates, ["2026-02", "2026-03"])
    raw = raw.reshape(-1, len(names), 5)
    features, valid = market_features(raw)
    train = features[: val * 8][valid[: val * 8]]
    features = ((features - train.mean(0)) / np.maximum(train.std(0), 1e-8)).clip(-8, 8)
    config = rl.EnvConfig(
        n_instruments=len(names),
        n_features=features.shape[-1],
        instrument_ids=tuple(names),
        lots=tuple(int(x) for x in lots),
        commission_bps=0,
        commission_sell_bps=3,
        slippage_bps=2,
        max_participation=0.02,
        max_positions=3,
        max_position_weight=1,
        max_gross_exposure=1,
        active_research=True,
        seed=seed,
        memory_lags=(1, 3, 6) if architecture in ("temporal", "categorical") else (),
        categorical=architecture == "categorical",
        max_hold_bars=6,
    )
    from dataclasses import replace

    def env(start, end, slippage=2, latency=1):
        window = slice(start * 8, end * 8)
        return rl.PortfolioEnv(
            features=features[window],
            prices=raw[window, :, 3],
            available=valid[window],
            tradable=valid[window],
            volumes=raw[window, :, 4],
            config=replace(config, slippage_bps=slippage, latency_steps=latency),
            sessions=np.repeat(np.arange(start, end), 8),
            rules=TradingRules(rebalance_bars=1, min_hold_bars=0, min_weight_band=0, turnover_daily_cap=0),
        )

    model = rl.PolicyAdapter("PPO", params={"n_steps": 256, "batch_size": 64, "n_epochs": 4})
    model.fit(env(0, val), total_timesteps=budget, seed=seed, eval_env=env(val, test))

    def report(target):
        metrics = rl.evaluate_policy(model, target, seed=seed)
        metrics.pop("fills", None)
        return metrics

    return dict(
        seed=seed,
        architecture=architecture,
        budget=budget,
        hashes=hashes,
        train=[dates[0], dates[val - 1]],
        validation=[dates[val], dates[test - 1]],
        test=[dates[test], dates[-1]],
        validation_metrics=report(env(val, test)),
        metrics=report(env(test, len(dates))),
        stress=report(env(test, len(dates), slippage=4)),
        delay=report(env(test, len(dates), latency=2)),
        diagnostics=model.diagnostics,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--steps", type=int, default=4096)
    parser.add_argument(
        "--architecture", choices=["temporal", "attention", "categorical"], default="temporal"
    )
    args = parser.parse_args()
    print(
        json.dumps(run(args.archive, args.seed, args.steps, args.architecture), allow_nan=False, default=str)
    )
