"""Direct PPO allocation on hourly closes, separate from the exit forecast."""

import json
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
from intraday_matrix import load

from traider.research import rl
from traider.research.net_exit import context
from traider.research.trading_rules import TradingRules


def compare(root, seed, extended=False):
    dates, bars, config, _ = load(root)
    split = np.searchsorted(dates, "2026-03-01")
    features = np.array([context(day, i, extended) for day in bars for i in range(2, 9)])
    prices = bars[:, 1:, :, 3].reshape(-1, len(config.instrument_ids))
    train = features[: 7 * split]
    normalized = np.clip((features - train.mean((0, 1))) / np.maximum(1e-8, train.std((0, 1))), -6, 6)

    def env(start, end):
        p = prices[start * 7 : end * 7]
        return rl.PortfolioEnv(
            features=normalized[start * 7 : end * 7],
            prices=p,
            available=p > 0,
            tradable=p > 0,
            config=replace(
                config, active_research=True, max_positions=4, max_position_weight=0.25, seed=seed
            ),
            sessions=np.repeat(np.arange(end - start), 7),
            rules=TradingRules(rebalance_bars=1, min_weight_band=0, min_hold_bars=0, turnover_daily_cap=0),
        )

    model = rl.PolicyAdapter("PPO")
    model.fit(env(0, split), total_timesteps=4096, seed=seed)
    result = rl.evaluate_policy(model, env(split, len(dates)), seed=seed)
    result.pop("fills")
    result["training"] = model.diagnostics.get("curriculum")
    return result


if __name__ == "__main__":
    print(json.dumps(compare(Path(sys.argv[1]), int(sys.argv[2]), "--extended" in sys.argv), allow_nan=False))
