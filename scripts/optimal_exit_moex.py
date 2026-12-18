"""Research only. Train through January, adjust on February, then freeze."""

import json
import sys
from pathlib import Path

import numpy as np
from memory_moex import load
from session_bandit import features

from traider.research.optimal_exit import fit, forecast, replay


def run(root):
    dates, names, lots, bars, _ = load(root, end="2026-09-08")
    start, test, end = np.searchsorted(dates, ["2026-02", "2026-03", "2026-09"])
    x = features(bars)
    result = {}
    for kind in ("ridge", "trees", "boost"):
        for seed in [17] if kind == "ridge" else [17, 23, 41]:
            models = fit(x[:start], bars[:start], kind, seed)
            q = forecast(models, x)

            def simulate(lo, hi, margin, slip=0.0002, q=q):
                return replay(q[lo:hi], dates[lo:hi], names, lots, bars[lo:hi], margin, slip)

            trials = []
            for margin in (7, 10, 15, 25, 40):
                r = simulate(start, test, margin)
                r.pop("events")
                trials.append(
                    dict(
                        **r,
                        margin=margin,
                        objective=r["pct"] + 0.4 * r["max_dd"] - 0.3 * max(0, 6 - r["trades"]),
                    )
                )
            selected = max(trials, key=lambda r: r["objective"])["margin"]
            stress = simulate(test, end, selected, 0.0004)
            stress.pop("events")
            lagged = np.full_like(q, -np.inf)
            lagged[:, 1:] = q[:, :-1]
            delay = simulate(test, end, selected, q=lagged)
            delay.pop("events")
            item = dict(
                delay=delay,
                trials=trials,
                margin=selected,
                test=simulate(test, end, selected),
                stress=stress,
                september=simulate(end, len(dates), selected),
            )
            result[f"{kind}-{seed}"] = item
            print(kind, seed, selected, item["test"]["pct"], item["test"]["trades"], file=sys.stderr)
    return result


if __name__ == "__main__":
    print(json.dumps(run(Path(sys.argv[1])), allow_nan=False))
