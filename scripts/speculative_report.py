"""Combine independently executed diagnostics and calculate a hindsight ceiling."""

import json
import sys
from importlib.metadata import version
from pathlib import Path

import numpy as np
from speculative_moex import RANK, RL, START, data


def merge(paths, expected):
    combined = {}
    models = {}
    for path in paths:
        part = json.loads(path.read_text())
        items = part.pop("models")
        if (combined and combined != part) or models.keys() & items.keys():
            raise ValueError(f"inconsistent runs: {path}")
        combined = part
        models.update(items)
    if set(models) != set(expected):
        raise ValueError("incomplete model list")
    for model in models.values():
        for mode in ("raw", "filtered"):
            metrics = model[mode]
            months = list(metrics["monthly_pct"].values())
            net = 100 * (np.prod(1 + np.array(months) / 100) - 1)
            if len(months) != 12 or abs(net - metrics["net_pct"]) > 0.0001:
                raise ValueError("monthly reconciliation failed")
    return dict(**combined, models=models)


def report(root, folder):
    fixed = merge([folder / f"annual{group}.json" for group in ("rank", *RL)], (*RANK, *RL))
    spec = merge([folder / f"spec{group}.json" for group in ("rank", "RL")], ("Basket", *RANK, *RL))
    days, bars, ids, x, _, _, hashes = data(root)
    if (
        hashes != spec["hashes"]
        or fixed["test"] != spec["test"]
        or not fixed["hashes"].items() <= hashes.items()
    ):
        raise ValueError("input mismatch")
    # Ex-post only. Ignore total cap, fees and lots, keep every positive return.
    # This array must never enter fitting, selection, or trade simulation.
    r = (bars[:, :, 3] / bars[:, :, 0] - 1)[np.arange(len(days))[:, None], ids]
    r = np.where(ids >= 0, r, 0.0)
    cap = np.minimum(0.12, 0.0025 / np.maximum(x[:, :, -1], 0.01))
    daily = (np.maximum(r, 0) * cap).sum(1)
    months = sorted({d[:7] for d in days if d >= START})
    ceiling = {
        m: round(float(100 * (np.prod(1 + daily[np.char.startswith(days, m)]) - 1)), 6) for m in months
    }
    packages = ["catboost", "gymnasium", "lightgbm", "numpy", "polars", "stable-baselines3", "torch"]
    return dict(
        environment={k: version(k) for k in packages},
        speculative=spec,
        fixed=fixed,
        hindsight_only_relaxed_gross_monthly_pct=ceiling,
    )


if __name__ == "__main__":
    print(json.dumps(report(Path(sys.argv[1]), Path(sys.argv[2])), indent=2, allow_nan=False))
