"""Compare constrained session policies with the previous noon-only actor."""

import argparse
import json
from pathlib import Path

import numpy as np
import torch
from memory_moex import HOURS, inputs, load, timed_trade

from traider.research.session_policy import predict, session_inputs, train


def outcomes(days, slip=0.0002):
    b, _, n, _ = days.shape
    out = np.zeros((b, 6, n * 3 + 1, 4))
    out[..., 3] = 1
    for d, day in enumerate(days):
        for t in range(6):
            for j in range(n):
                tape = day[2 + t :, j]
                if not np.isfinite(tape[0, 0]):
                    continue
                for k, h in enumerate(HOURS):
                    price, pnl, cost, _, count = timed_trade(tape, h, slip)
                    out[d, t, 3 * j + k] = price, pnl, cost, count
    return out


def evaluate(actions, quotes, lots, names, dates, delay=0, once=False):
    nav = peak = 1e6
    dd = fees = wins = 0
    ledger = []
    monthly = {}
    for day, decision, book in zip(dates, actions, quotes, strict=True):
        month = day[:7]
        monthly.setdefault(month, nav)
        t = 0
        while t + delay < 6:
            action = int(decision[t])
            j, k = divmod(action, 3)
            if j == len(names):
                t += 1
                continue
            price, pnl, cost, count = book[t + delay, action]
            qty = int(nav / (price * lots[j])) * int(lots[j]) if price > 0 else 0
            if qty <= 0:
                t += 1
                continue
            nav += qty * pnl
            wins += int(pnl > 0)
            fees += cost * qty
            peak = max(peak, nav)
            dd = min(dd, nav / peak - 1)
            ledger.append([day, 12 + t + delay, names[j], HOURS[k], int(count), round(pnl * qty, 2)])
            t += int(count) + delay
            if once:
                break
    start = [*monthly.values(), nav]
    return dict(
        pct=round((nav / 1e6 - 1) * 100, 4),
        max_dd=round(dd * 100, 3),
        trades=len(ledger),
        wins=wins,
        hit=round(100 * wins / len(ledger), 2) if ledger else None,
        fees=round(fees, 2),
        months={m: round(100 * (start[i + 1] / start[i] - 1), 3) for i, m in enumerate(monthly)},
        ledger=ledger,
    )


def run(root, mode, seed, save):
    dates, names, lots, bars, _ = load(root)
    pairs = [inputs(bars, e) for e in range(2, 8)]
    valid = torch.stack([r[1] for r in pairs], 1)
    x = session_inputs(torch.stack([r[0] for r in pairs], 1), valid)
    dates = dates[4:]
    bars = bars[4:]
    val, split = np.searchsorted(dates, ["2026-02", "2026-03"])
    book = outcomes(bars)
    price, pnl = book[:val, ..., 0], book[:val, ..., 1]
    reward = torch.tensor(
        100 * np.log1p(np.divide(pnl, price, out=np.zeros_like(pnl), where=price > 0)), dtype=torch.float32
    )
    length = torch.tensor(book[:val, ..., 3], dtype=torch.long)
    best = None
    for epoch, model in train(x[:val], valid[:val], reward, length, mode, seed):
        scores = predict(model, x[val:split], valid[val:split], mode)
        for margin in [0.0, 0.03, 0.08, 0.15] if mode == "net" else [0.0, 0.5, 1.0]:
            adjusted = scores.clone()
            adjusted[:, :, -1] += margin
            a = adjusted.argmax(-1).numpy()
            r = evaluate(a, book[val:split], lots, names, dates[val:split])
            objective = r["pct"] + 0.4 * r["max_dd"] - 0.3 * max(0, 6 - r["trades"])
            if best is None or objective > best[0]:
                best = (
                    objective,
                    epoch,
                    margin,
                    {k: v.clone() for k, v in model.state_dict().items()},
                    r["pct"],
                )
    _, epoch, margin, state, val_pct = best
    model.load_state_dict(state)
    torch.save(dict(state=state, mode=mode, margin=margin, seed=seed, epoch=epoch), save)
    scores = predict(model, x[split:], valid[split:], mode)
    scores[:, :, -1] += margin
    actions = scores.argmax(-1).numpy()
    summary = dict(mode=mode, seed=seed, epoch=epoch, margin=margin, validation=val_pct)
    for name in ["base", "delay", "stress", "once"]:
        quotes = outcomes(bars[split:], 0.0004) if name == "stress" else book[split:]
        r = evaluate(actions, quotes, lots, names, dates[split:], int(name == "delay"), name == "once")
        if name != "base":
            r.pop("ledger")
        summary[name] = r
    return summary


if __name__ == "__main__":
    torch.set_num_threads(1)
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("mode", choices=["net", "ppo"])
    parser.add_argument("seed", type=int)
    parser.add_argument("save", type=Path)
    args = parser.parse_args()
    print(json.dumps(run(args.root, args.mode, args.seed, args.save), allow_nan=False))
