"""Estimate net first-exit returns from training sessions only."""

import json
import sys
from pathlib import Path

import numpy as np
from intraday_matrix import load

from traider.research.net_exit import net_sessions
from traider.research.scalp import simulate


def main(root, stress=False):
    dates, bars, cfg, _ = load(root)
    split = np.searchsorted(dates, "2026-03-01")
    result = {}
    for hold in (3,) if stress else (1, 3, 6):
        for seed, take in (
            [(s, 0.05) for s in (17, 23, 41, 53, 71)]
            if stress
            else [(17, t) for t in (0.005, 0.01, 0.02, 0.03, 0.05)]
        ):
            sessions = net_sessions(bars, split, hold, take, seed=seed)
            if stress:
                delayed = [(a, np.vstack([np.zeros_like(sc[:1]), sc[:-1]])) for a, sc in sessions]
                result[str(seed)] = dict(
                    base=simulate(sessions, cfg.lots, hold, take, focus=True),
                    double_slip=simulate(sessions, cfg.lots, hold, take, focus=True, slip=0.0004),
                    delay_one_hour=simulate(delayed, cfg.lots, hold, take, focus=True),
                    halves=[
                        simulate(part, cfg.lots, hold, take, focus=True)
                        for part in (sessions[: len(sessions) // 2], sessions[len(sessions) // 2 :])
                    ],
                )
                continue
            result[f"{hold * 60}-{100 * take:.1f}"] = [
                simulate(sessions, cfg.lots, hold, take, focus=mode) for mode in (False, True)
            ]
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main(Path(sys.argv[1]), "--stress" in sys.argv)
