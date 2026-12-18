"""Re-run the March-August comparison across the full archive, including gaps."""

import json
import sys
from pathlib import Path

import numpy as np
from memory_moex import load
from session_bandit import features

from traider.research.net_exit import outcomes
from traider.research.overlays import ENSEMBLE_SEEDS, aggregate, base_model
from traider.research.scalp import simulate


def run(root):
    dates, _, lots, bars, _ = load(root, end="2026-09-08")
    split = np.searchsorted(dates, "2026-03")
    end = np.searchsorted(dates, "2026-09")
    x = features(bars)
    y = np.zeros(x[:split].shape[:-1])
    for d, day in enumerate(bars[:split]):
        for i in range(2, 8):
            y[d, i - 2] = outcomes(day, i, 3, 0.05, 0.004, 0.0003, 0.0002)
    valid = np.isfinite(y) & np.isfinite(x[:split]).all(-1)
    query = x[split:]
    present = np.isfinite(query).all(-1)
    forecasts = {}
    for seed in ENSEMBLE_SEEDS:
        model = base_model(seed).fit(x[:split][valid], y[valid])
        forecasts[str(seed)] = model.predict(query[present], thread_count=1)
    p = np.stack(list(forecasts.values()))
    forecasts["mean"] = aggregate(p, "CatBoostMean")
    forecasts["consensus"] = aggregate(p, "CatBoostConsensus")
    result = {}
    for name, pred in forecasts.items():
        scores = np.zeros(present.shape)
        scores[present] = np.where(pred > 2, 3 + 2 * (pred - 2) / 13, 0)
        rows = {}
        for scenario, delay, slip, focus in [
            ("base", 0, 0.0002, True),
            ("stress", 0, 0.0004, True),
            ("delay", 1, 0.0002, True),
            ("spread", 0, 0.0002, False),
            ("september", 0, 0.0002, True),
        ]:
            tape = []
            section = slice(end - split, None) if scenario == "september" else slice(0, end - split)
            for day, score in zip(bars[split:][section], scores[section], strict=True):
                s = np.zeros(day.shape[:2])
                s[1 + delay : 7] = score[: 6 - delay]
                tape.append((day, s))
            r = simulate(tape, lots, 3, 0.05, focus=focus, slip=slip)
            r["hit"] = round(100 * r["wins"] / r["trades"], 2) if r["trades"] else None
            rows[scenario] = r
        result[name] = rows
    return result


if __name__ == "__main__":
    print(json.dumps(run(Path(sys.argv[1])), allow_nan=False))
