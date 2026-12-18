"""Paired net-exit comparison on the same hourly archive."""

import json
import sys
from pathlib import Path

import numpy as np
from intraday_matrix import load

from traider.research.net_exit import net_sessions
from traider.research.overlays import MODELS, RL
from traider.research.scalp import simulate


def run(root, seed, extended=False):
    dates, bars, cfg, hashes = load(root)
    split = np.searchsorted(dates, "2026-03-01")
    results = {}
    for name in MODELS if seed == 17 else ("CatBoost", *RL):
        sessions = net_sessions(bars, split, 3, 0.05, seed=seed, strategy=name, extended=extended)
        delayed = [
            (a, *(np.vstack([np.zeros_like(m[:1]), m[:-1]]) for m in layers)) for a, *layers in sessions
        ]
        results[name] = {
            key: simulate(days, cfg.lots, 3, 0.05, focus=focus, slip=slip)
            for key, days, focus, slip in (
                ("focus", sessions, True, 0.0002),
                ("spread", sessions, False, 0.0002),
                ("delay", delayed, True, 0.0002),
                ("stress", sessions, True, 0.0004),
            )
        }
        print(name, results[name]["focus"]["pct"], file=sys.stderr, flush=True)
    return dict(
        seed=seed,
        extended=extended,
        train=[dates[0], dates[split - 1]],
        test=[dates[split], dates[-1]],
        hashes=hashes,
        models=results,
    )


if __name__ == "__main__":
    print(json.dumps(run(Path(sys.argv[1]), int(sys.argv[2]), "--extended" in sys.argv), allow_nan=False))
