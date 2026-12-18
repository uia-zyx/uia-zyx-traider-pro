"""Historical standalone RL experiment. Requires one hourly CSV per ticker."""

import csv
import hashlib
import json
import sys
from pathlib import Path

import numpy as np
import torch

from traider.research.memory_policy import fit
from traider.research.scalp import exit_price

HOURS = (1, 3, 6)


def load(root, end="2026-09"):
    hashes = {}

    def rows(name):
        raw = (root / (name + ".csv")).read_bytes()
        hashes[name] = hashlib.sha256(raw).hexdigest()
        return csv.DictReader(raw.decode("utf-8-sig").splitlines())

    lots = {r["ticker"]: int(r["lot_size"]) for r in rows("instruments")}
    keys = set()
    tapes = []
    for name in lots:
        data = {}
        for r in rows(name):
            ts = r["datetime_msk"]
            if "2025-08" <= ts < end and r["session"] == "REGULAR" and 10 <= int(ts[11:13]) < 18:
                key = ts[:10], int(ts[11:13])
                if key in data:
                    raise ValueError("duplicate")
                data[key] = [float(r[k]) for k in ("open", "high", "low", "close", "volume")]
                keys.add(key[0])
        tapes.append(data)
    days = sorted(keys)
    a = np.full((len(days), 8, len(lots), 5), np.nan)
    for d, day in enumerate(days):
        for j, tape in enumerate(tapes):
            for i in range(8):
                if (day, 10 + i) in tape:
                    a[d, i, j] = tape[day, 10 + i]
    return np.array(days), list(lots), np.array(list(lots.values())), a, hashes


def inputs(a, entry=2):
    # At noon the last visible candle is 11:00-12:00 Moscow.
    x = a.reshape(-1, a.shape[2], 5)
    windows = np.stack([x[d * 8 + entry - 32 : d * 8 + entry] for d in range(4, len(a))])
    valid = np.isfinite(windows).all((1, 3)) & (windows > 0).all((1, 3))
    o, h, low, c, v = np.where(valid[:, None, :, None], windows, 1.0).transpose(3, 0, 1, 2)
    prev = np.concatenate([o[:, :1], c[:, :-1]], 1)
    f = np.stack(
        [
            (c / o - 1) * 100,
            (c / prev - 1) * 100,
            (h / low - 1) * 100,
            (c - low) / np.maximum(h - low, 1e-8),
            (h - np.maximum(o, c)) / o * 100,
            (np.minimum(o, c) - low) / o * 100,
            np.log(v / np.maximum(v.mean(1, keepdims=True), 1)),
            (o / prev - 1) * 100,
        ],
        -1,
    )
    return torch.tensor(f.transpose(0, 2, 1, 3).clip(-6, 6), dtype=torch.float32), torch.tensor(valid)


def trade(tape, hours, slip=0.0002, take=0.05, stop=0.01):
    return timed_trade(tape, hours, slip, take, stop)[:4]


def timed_trade(tape, hours, slip=0.0002, take=0.05, stop=0.01):
    if not np.isfinite(tape[0, 0]):
        return 0, 0, 0, "missing", 1
    entry = tape[0, 0]
    for elapsed, bar in enumerate(tape[:hours], 1):
        if not np.isfinite(bar).all():
            raise ValueError("unpriced open position")
        px, reason = exit_price(bar, entry, take, stop)
        if reason != "hold":
            break
    paid = entry * (1 + slip)
    net = px * (1 - slip) * 0.9997 - paid
    return paid, net, entry * slip + px * (1 - (1 - slip) * 0.9997), reason, elapsed


def run(root, expected=False, seeds=(17, 23, 41)):
    dates, names, lots, bars, hashes = load(root)
    x, mask = inputs(bars)
    rolling = [inputs(bars, i) for i in range(2, 8)]
    dates = dates[4:]
    bars = bars[4:]
    split = np.searchsorted(dates, "2026-03")
    val = np.searchsorted(dates, "2026-02")
    reward = np.zeros((split, 3 * len(names) + 1))
    for d in range(split):
        for j in np.flatnonzero(mask[d].numpy()):
            for k, h in enumerate(HOURS):
                price, pnl, *_ = trade(bars[d, 2:, j], h)
                reward[d, 3 * j + k] = pnl / price if price else 0

    def report(actions, slip=0.0002, delay=0):
        nav = peak = 1e6
        dd = fees = 0
        ledger = []
        monthly = {}
        for d, idx in enumerate(actions, split):
            month = dates[d][:7]
            monthly.setdefault(month, nav)
            j, k = divmod(int(idx), 3)
            if j == len(names):
                continue
            price, pnl, cost, why = trade(bars[d, 2 + delay :, j], HOURS[k], slip)
            if not price:
                continue
            qty = int(nav / (price * lots[j])) * int(lots[j])
            if not qty:
                continue
            nav += qty * pnl
            fees += qty * cost
            peak = max(peak, nav)
            dd = min(dd, nav / peak - 1)
            ledger.append([dates[d], names[j], HOURS[k], round(qty * pnl, 2), why])
        starts = [*monthly.values(), nav]
        return dict(
            pct=round((nav / 1e6 - 1) * 100, 3),
            max_dd_pct=round(dd * 100, 3),
            fees=round(fees, 2),
            trades=len(ledger),
            months={m: round((starts[i + 1] / starts[i] - 1) * 100, 3) for i, m in enumerate(monthly)},
            ledger=ledger,
        )

    def frequent(model):
        # Apply the same trained policy again when flat, truncate at session end.
        with torch.no_grad():
            choices = [model(u[split:], m[split:])[0].argmax(1).tolist() for u, m in rolling]
        nav = peak = 1e6
        dd = fees = 0
        ledger = []
        for d in range(split, len(dates)):
            slot = 0
            while slot < 6:
                j, k = divmod(choices[slot][d - split], 3)
                if j == len(names):
                    slot += 1
                    continue
                tape = bars[d, 2 + slot :, j]
                paid, pnl, cost, why = trade(tape, HOURS[k])
                if not paid:
                    slot += 1
                    continue
                quantity = int(nav / (paid * lots[j])) * int(lots[j])
                if not quantity:
                    slot += 1
                    continue
                nav += pnl * quantity
                fees += cost * quantity
                peak = max(peak, nav)
                dd = min(dd, nav / peak - 1)
                ledger.append([dates[d], 12 + slot, names[j], HOURS[k], round(pnl * quantity, 2), why])
                duration = 0
                for bar in tape[: HOURS[k]]:
                    duration += 1
                    if exit_price(bar, tape[0, 0], 0.05, 0.01)[1] != "hold":
                        break
                slot += duration
        return dict(
            pct=round((nav / 1e6 - 1) * 100, 3),
            max_dd_pct=round(dd * 100, 3),
            fees=round(fees, 2),
            trades=len(ledger),
            ledger=ledger,
        )

    results = {}
    for algo, arch in (
        [("ExpectedPG", "gru")] if expected else [("PPO", "last"), ("PPO", "gru"), ("A2C", "gru")]
    ):
        for seed in seeds:
            model, epoch = fit(
                x[:split], mask[:split], torch.tensor(reward, dtype=torch.float32), val, algo, arch, seed
            )
            with torch.no_grad():
                a = model(x[split:], mask[split:])[0].argmax(1).tolist()
            r = report(a)
            r["frequent"] = frequent(model)
            r.update(epoch=epoch, delay=report(a, delay=1)["pct"], stress=report(a, 0.0004)["pct"])
            results[f"{algo}-{arch}-{seed}"] = r
            print(algo, arch, seed, r["pct"], r["trades"], file=sys.stderr, flush=True)
    by_asset = {}
    for j, name in enumerate(names):
        by_asset[name] = [
            report([3 * j + k if ok else 3 * len(names) for ok in mask[split:, j]])["pct"] for k in range(3)
        ]
    return dict(
        hashes=hashes,
        train=[dates[0], dates[val - 1]],
        validation=[dates[val], dates[split - 1]],
        test=[dates[split], dates[-1]],
        eligible=dict(zip(names, mask[split:].sum(0).tolist(), strict=True)),
        fixed_by_asset=by_asset,
        results=results,
    )


if __name__ == "__main__":
    torch.set_num_threads(1)
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--expected", action="store_true")
    parser.add_argument("--seeds", type=int, nargs="+", default=[17, 23, 41])
    args = parser.parse_args()
    print(json.dumps(run(args.root, args.expected, args.seeds), allow_nan=False))
