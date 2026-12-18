"""One-step action values from observed net trades. Independent of neural actors."""

import json
import sys
from pathlib import Path

import numpy as np
from catboost import CatBoostRegressor
from memory_moex import load
from session_moex import evaluate, outcomes

from traider.research.net_exit import context


def features(days):
    _b, _, n, _ = days.shape
    valid = np.isfinite(days).all(-1) & (days > 0).all(-1)
    result = []
    for day, mask in zip(days, valid, strict=True):
        slots = []
        for i in range(2, 8):
            allowed = mask[:i].all(0)
            frame = np.full((n, 10), np.nan)
            if allowed.any():
                frame[allowed] = context(day[:i, allowed], i)
            slots.append(frame)
        result.append(slots)
    return np.array(result)


def decide(q, threshold):
    flat = q.reshape(len(q), 6, -1)
    cash = np.full((*flat.shape[:2], 1), threshold)
    return np.concatenate([flat, cash], 2).argmax(-1)


def run(root, save):
    dates, names, lots, bars, _ = load(root)
    val, split = np.searchsorted(dates, ["2026-02", "2026-03"])
    book = outcomes(bars)
    stress = outcomes(bars[split:], 0.0004)
    x = features(bars)
    valid = np.isfinite(x).all(-1)
    reward = book[:val, :, :-1].reshape(val, 6, len(names), 3, 4)
    paid = reward[..., 0]
    target = 100 * np.divide(reward[..., 1], paid, out=np.zeros_like(paid), where=paid > 0)
    train = valid[:val] & (paid > 0).all(-1)
    rows = []
    for seed in [17, 23, 41]:
        # Multi-output regression preserves covariance of the exit horizons.
        model = CatBoostRegressor(
            loss_function="MultiRMSE",
            iterations=140,
            depth=5,
            learning_rate=0.045,
            random_seed=seed,
            l2_leaf_reg=12,
            verbose=False,
            allow_writing_files=False,
            thread_count=1,
        )
        model.fit(x[:val][train], target[train])
        model.save_model(str(save / f"bandit{seed}.cbm"))
        scores = np.full((*valid.shape, 3), -np.inf)
        scores[valid] = model.predict(x[valid], thread_count=1)
        best = None
        for threshold in (0.0, 0.025, 0.05, 0.1, 0.15, 0.25):
            a = decide(scores[val:split], threshold)
            r = evaluate(a, book[val:split], lots, names, dates[val:split])
            objective = r["pct"] + 0.4 * r["max_dd"] - 0.3 * max(0, 6 - r["trades"])
            if best is None or objective > best[0]:
                best = objective, threshold, r["pct"]
        _, threshold, v = best
        actions = decide(scores[split:], threshold)
        row = dict(seed=seed, mode="bandit", margin=threshold, validation=v)
        for key in ["base", "delay", "stress", "once"]:
            r = evaluate(
                actions,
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
    print(json.dumps(run(Path(sys.argv[1]), Path(sys.argv[2])), allow_nan=False))
