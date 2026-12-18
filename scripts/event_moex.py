"""Event-conditioned entry experiments. Fixed hypotheses, thresholds fit before February."""

import json
import sys
from pathlib import Path

import numpy as np
from memory_moex import load
from session_bandit import features
from session_moex import evaluate, outcomes


def events(x, limits):
    ret = x[..., 0]
    width = x[..., 2]
    allowed = np.isfinite(ret)
    for name, value, threshold, horizon in [
        ("rebound", -ret, limits["drop"], 0),
        ("range", width, limits["range"], 2),
        ("range_rebound", np.where(ret < 0, width, -np.inf), limits["range"], 0),
        ("expansion", np.where(x[..., 4] > 0, width, -np.inf), limits["range"], 2),
    ]:
        score = np.where(allowed & (value >= threshold), value, -np.inf)
        yield name, np.where(np.isfinite(score.max(-1)), 3 * score.argmax(-1) + horizon, 3 * x.shape[2])


def run(root):
    dates, names, lots, bars, _ = load(root)
    val, split = np.searchsorted(dates, ["2026-02", "2026-03"])
    book = outcomes(bars)
    stress = outcomes(bars[split:], 0.0004)
    x = features(bars)
    limits = {
        "range": float(np.nanquantile(x[:val, ..., 2], 0.99)),
        "drop": float(np.nanquantile(-x[:val, ..., 0], 0.99)),
    }
    rows = []
    for name, a in events(x, limits):
        v = evaluate(a[val:split], book[val:split], lots, names, dates[val:split])
        row = dict(mode=name, limits=limits, validation=v["pct"])
        for key in ["base", "delay", "stress", "once"]:
            r = evaluate(
                a[split:],
                stress if key == "stress" else book[split:],
                lots,
                names,
                dates[split:],
                int(key == "delay"),
                key == "once",
            )
            if key != "base":
                r.pop("ledger")
            row[key] = r
        rows.append(row)
    return rows


if __name__ == "__main__":
    print(json.dumps(run(Path(sys.argv[1])), allow_nan=False))
