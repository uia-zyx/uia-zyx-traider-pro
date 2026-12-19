"""Measure cross-sectional feature stability at the actual delayed execution horizon."""
import argparse
import json
from collections import defaultdict
from datetime import datetime, UTC, timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np
from scipy.stats import rankdata

from auto_archive_check import load
from traider.research import graph as G, trainer as T, rl_trainer as RT
from traider.routers import research


def daily_interval(samples):
    """Descriptive day-block bootstrap; preserve dependence within sessions."""
    daily = defaultdict(list)
    for day, value in samples:
        daily[day].append(value)
    sums = np.array([sum(v) for v in daily.values()])
    counts = np.array([len(v) for v in daily.values()])
    if len(sums) < 2:
        return None
    ids = np.random.default_rng(42).integers(len(sums), size=(1000, len(sums)))
    means = sums[ids].sum(1) / counts[ids].sum(1)
    return [float(v) for v in np.quantile(means, [0.025, 0.975])]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--next-open", action="store_true")
    args = parser.parse_args()
    frame, lots, _ = load(args.archive)
    with patch.object(T, "manifest_summary", return_value={"interval_min": 60}):
        _, request = research.resolve_automatic(research.PreflightRequest(
            dataset="archive", algorithms=["PPO"], auto_training=True,
            budget="quick", device="cpu"))
    panel = T.build_panel(frame, feature_ids=request["feature_ids"], graph=G.FeatureGraph.from_dict(request["graph"]),
                          horizon_bars=6, use_cache=False, interval_min=60,
                          lots_by_instrument=lots, policy_observations_only=True)
    raw, _ = RT.dense_arrays(panel)
    entries = panel.prices
    if args.next_open:
        aligned = panel.frame.select("ts", "instrument_id").join(
            frame.select("ts", "instrument_id", "open"), on=["ts", "instrument_id"],
            how="left", maintain_order="left")
        if aligned.height != panel.height:
            raise ValueError("OHLC alignment is not one-to-one")
        entries = np.full_like(panel.prices, np.nan)
        entries[panel.step_index, panel.step_instrument] = aligned["open"].to_numpy()
    sessions = RT.step_sessions(panel)
    windows = (("train", datetime(2025,8,1,tzinfo=UTC), datetime(2026,2,1,tzinfo=UTC)),
               ("validation", datetime(2026,2,1,tzinfo=UTC), datetime(2026,3,1,tzinfo=UTC)),
               ("archive_test", datetime(2026,3,1,tzinfo=UTC), datetime(2026,9,1,tzinfo=UTC)))
    names = getattr(panel,"feature_ids",None)
    if names is None or len(names) != raw.shape[-1]:
        names = request["feature_ids"]
    assert len(names) == raw.shape[-1], (names,raw.shape)
    for label, lo, hi in windows:
        for holding in (1,3,6):
            by_feature = [[] for _ in names]
            offset = holding - int(args.next_open)
            for t in range(len(panel.steps)-1-offset):
                entry, exit = t+1, t+1+offset
                if not (lo <= panel.steps[t] and panel.steps[exit] < hi and sessions[t] == sessions[exit]):
                    continue
                mask = panel.available[t] & panel.tradable[t] & panel.available[entry] & panel.tradable[entry] & panel.available[exit] & panel.tradable[exit]
                mask &= (entries[entry] > 0) & (panel.prices[exit] > 0)
                if mask.sum() < 5:
                    continue
                y = rankdata(panel.prices[exit,mask]/entries[entry,mask]-1)
                y = y-y.mean()
                norm_y = np.linalg.norm(y)
                if norm_y == 0:
                    continue
                for j, values in enumerate(raw[t, mask].T):
                    if not np.isfinite(values).all():
                        continue
                    x = rankdata(values)
                    x = x-x.mean()
                    norm_x = np.linalg.norm(x)
                    if norm_x:
                        by_feature[j].append((int(sessions[t]), float(x @ y / (norm_x*norm_y))))
            print(json.dumps({"window":label,"hold_bars":holding,"entry":"next_open" if args.next_open else "next_close","features":{
                name: {"mean_ic":float(np.mean([r for _,r in v])),"n":len(v),"day_block_ci95":daily_interval(v)} for name,v in zip(names,by_feature) if v
            }}),flush=True)


if __name__ == "__main__":
    main()
