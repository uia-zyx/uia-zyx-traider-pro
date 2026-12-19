"""Research-only probability model with a separate chronological calibration block."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import numpy as np
from barrier_probability_research import expected_scores
from barrier_research import barrier_labels, replay_barriers
from research_cycle import BUY, SELL, TARGET, features, load, schedule


def calibrate(scores, y, valid, calibration, clock, minimum_days=10):
    """Estimate a conservative conditional mean net payoff by equal-frequency score bins.

    Daily means limit pseudo-replication of overlapping trades. The penalty is
    a heuristic uncertainty adjustment, not a simultaneous confidence interval.
    Outside the past score support or with sparse daily coverage: abstain.
    """
    mask = valid & calibration[:, None] & np.isfinite(scores) & np.isfinite(y)
    result = np.full(y.shape, np.nan)
    if mask.sum() < 100:
        return result
    edges = np.unique(np.quantile(scores[mask], np.linspace(0, 1, 6)))
    days = np.asarray([d.date() for d in clock])
    for i, (low, high) in enumerate(zip(edges[:-1], edges[1:])):
        inside = (scores >= low) & ((scores <= high) if i == len(edges)-2 else (scores < high))
        used = mask & inside
        daily = np.array([y[used & (days == day)[:, None]].mean() - BUY - SELL
                          for day in np.unique(days[used.any(axis=1)])])
        if daily.size >= minimum_days:
            result[inside & valid] = daily.mean() - daily.std(ddof=1)/np.sqrt(daily.size)
    return result


def run(a):
    x, valid, _ = features(a)
    months = np.array([d.strftime("%Y-%m") for d in a.clock])
    configs = []
    for h in (2, 4, 6):
        en, ex = schedule(a, h)
        for stop, target in ((.006, .015), (.012, .03)):
            configs.append((h, stop, target, en, ex, barrier_labels(a, en, ex, stop, target)))
    for month in sorted(set(months) & {f"2026-{i:02}" for i in range(1, 9)}):
        calibration, *prior = sorted(m for m in set(months) if m < month)[-3:]
        val = [np.flatnonzero(months == v) for v in prior]
        test = np.flatnonzero(months == month)
        candidates = []
        for h, stop, target, en, ex, y in configs:
            train = (months < calibration) & (ex >= 0)
            ids = np.flatnonzero(train)
            train[ids] &= months[ex[ids]] < calibration
            cal = (months == calibration) & (ex >= 0)
            ids = np.flatnonzero(cal)
            cal[ids] &= months[ex[ids]] == calibration
            raw = expected_scores(x, y, valid, train)
            s = calibrate(raw, y, valid, cal, a.clock)
            for th in (.0005, .0015, .003):
                rs = [replay_barriers(a, s, valid, en, ex, v, th, stop, target) for v in val]
                if min(r["trades"] for r in rs) >= 12:
                    q = min(r["net"] - .5*r["drawdown"] for r in rs)
                    candidates.append((q, (h, stop, target, th), s, en, ex, rs))
        row = dict(month=month, calibration_month=calibration, validation_months=prior,
                   tested=18, eligible=len(candidates), chosen=None)
        if candidates:
            q, recipe, s, en, ex, rs = max(candidates, key=lambda x: x[0])
            _, stop, target, th = recipe
            r = replay_barriers(a, s, valid, en, ex, test, th, stop, target)
            stress = replay_barriers(a, s, valid, en, ex, test, th, stop, target, 2)
            row["best_active"] = dict(recipe=recipe, score=q, validation=rs, test=r, stress=stress)
            if q > 0:
                row.update(chosen=recipe, test=r, stress=stress)
        if row["chosen"] is None:
            row.update(test=dict(net=0., drawdown=0., trades=0), stress=dict(net=0., drawdown=0., trades=0))
        row["target_reached"] = row["test"]["net"] >= TARGET
        yield row


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    arg = parser.parse_args()
    a = load(arg.archive)
    with arg.output.open("w") as f:
        f.write(json.dumps(dict(archive_sha256=a.hashes, symbols=a.symbols, research_only=True))+"\n")
        for r in run(a):
            f.write(json.dumps(r)+"\n")
            f.flush()
            print(r["month"], r["chosen"], r["test"]["net"], flush=True)


if __name__ == "__main__":
    main()
