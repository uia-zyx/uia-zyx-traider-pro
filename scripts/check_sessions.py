"""Validation-only exit selection and separate frozen September replay."""

import argparse
import json
from pathlib import Path

import numpy as np
import torch
from catboost import CatBoostRegressor
from event_moex import events
from memory_moex import HOURS, inputs, load, timed_trade
from session_bandit import decide, features
from session_moex import evaluate

from traider.research.session_policy import SessionActor, predict, session_inputs


def signals(root, folder):
    dates, names, lots, bars, _ = load(root, end="2026-09-08")
    # Include September 1-7 only. September 8 is incomplete.
    x = features(bars)
    prior = x[dates < "2026-02"]
    limits = dict(
        range=float(np.nanquantile(prior[..., 2], 0.99)), drop=float(np.nanquantile(-prior[..., 0], 0.99))
    )
    actions = dict(events(x, limits))
    ok = np.isfinite(x).all(-1)
    pairs = [inputs(bars, e) for e in range(2, 8)]
    valid = torch.stack([r[1] for r in pairs], 1)
    w = session_inputs(torch.stack([r[0] for r in pairs], 1), valid)
    val = np.searchsorted(dates, "2026-02")
    for mode in ("ppo", "net"):
        for seed in (17, 23, 41):
            ckpt = torch.load(folder / f"{mode}{seed}.pt", weights_only=True, map_location="cpu")
            model = SessionActor()
            model.load_state_dict(ckpt["state"])
            scores = predict(model.eval(), w[val - 4 :], valid[val - 4 :], mode)
            scores[:, :, -1] += ckpt["margin"]
            actions[mode + str(seed)] = np.pad(
                scores.argmax(-1).numpy(), ((val, 0), (0, 0)), constant_values=3 * len(names)
            )
    for row in json.loads((folder / "bandit23.json").read_text()):
        seed = row["seed"]
        model = CatBoostRegressor()
        model.load_model(str(folder / f"bandit{seed}.cbm"))
        scores = np.full((*ok.shape, 3), -np.inf)
        scores[ok] = model.predict(x[ok], thread_count=1)
        actions["bandit" + str(seed)] = decide(scores, row["margin"])
    return dates[val:], names, lots, bars[val:], {k: v[val:] for k, v in actions.items()}


def quote_selected(bars, actions, take, stop, slip, delay):
    days, _, n, _ = bars.shape
    q = np.zeros((days, 6, 3 * n + 1, 4))
    for d, choices in enumerate(actions):
        for slot, action in enumerate(choices):
            j, k = divmod(int(action), 3)
            t = slot + delay
            if j == n or t >= 6:
                continue
            tape = bars[d, 2 + t :, j]
            paid, pnl, fee, _, count = timed_trade(tape, HOURS[k], slip, take, stop)
            q[d, t, action] = paid, pnl, fee, count
    return q


def select(actions, bars, lots, names, dates):
    """Fixed selection rule. Only February is passed in."""
    best = None
    for take in (0.005, 0.01, 0.02, 0.05):
        for stop in (0.004, 0.01, 0.02):
            q = quote_selected(bars, actions, take, stop, 0.0002, 0)
            for once in (True, False):
                r = evaluate(actions, q, lots, names, dates, once=once)
                score = r["pct"] + 0.4 * r["max_dd"] - 0.3 * max(0, 6 - r["trades"])
                if best is None or score > best[0]:
                    best = (
                        score,
                        dict(take=take, stop=stop, once=once, validation=r["pct"], count=r["trades"]),
                    )
    return best[1]


def run(root, folder):
    dates, names, lots, bars, actions = signals(root, folder)
    start, end = np.searchsorted(dates, ["2026-03", "2026-09"])
    results = {}
    for name, a in actions.items():
        p = select(a[:start], bars[:start], lots, names, dates[:start])
        result = dict(config=p)
        for key, sl, delay, slip in [
            ("test", slice(start, end), 0, 0.0002),
            ("stress", slice(start, end), 0, 0.0004),
            ("delay", slice(start, end), 1, 0.0002),
            ("september", slice(end, None), 0, 0.0002),
        ]:
            q = quote_selected(bars[sl], a[sl], p["take"], p["stop"], slip, delay)
            r = evaluate(a[sl], q, lots, names, dates[sl], delay, p["once"])
            if key in ["delay", "stress"]:
                r.pop("ledger")
            result[key] = r
        results[name] = result
    return dict(
        validation=dates[:start].tolist(),
        test=[dates[start], dates[end - 1]],
        holdout=dates[end:].tolist(),
        results=results,
    )


if __name__ == "__main__":
    torch.set_num_threads(1)
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    print(json.dumps(run(args.root, args.folder), allow_nan=False))
