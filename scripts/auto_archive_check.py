"""Fixed-window diagnostic for automatic research recipes on local MOEX CSVs.

No tuning on the March–August window. The same archive has been used in prior
research, so this is not a new independent holdout. CSVs are not committed.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from datetime import datetime, timedelta, UTC
from pathlib import Path
from unittest.mock import patch

import numpy as np
import polars as pl

from traider.research import graph as G, registry, rl, rl_trainer as RT, trainer as T
from traider.research.splits import Fold
from traider.research.trading_rules import TradingRules
from traider.routers import research


def load(root: Path):
    lots = {r["ticker"]: int(r["lot_size"]) for r in csv.DictReader(
        (root / "instruments.csv").open(encoding="utf-8-sig"))}
    rows, hashes = [], {}
    for ticker in lots:
        file = root / (ticker + ".csv")
        raw = file.read_bytes()
        hashes[ticker] = hashlib.sha256(raw).hexdigest()
        for row in csv.DictReader(raw.decode("utf-8-sig").splitlines()):
            stamp = row["datetime_msk"]
            if not ("2025-08" <= stamp < "2026-09" and row["session"] == "REGULAR"
                    and 10 <= int(stamp[11:13]) < 18):
                continue
            t = datetime.fromisoformat(row["datetime_utc"])
            values = {k: float(row[k]) for k in ("open", "high", "low", "close", "volume")}
            if not all(np.isfinite(v) and v > 0 for v in values.values()):
                continue
            rows.append(dict(ts=t, available_at=t + timedelta(hours=1),
                             instrument_id=ticker, **values))
    return pl.DataFrame(rows), lots, hashes


def metrics(values):
    return {k: values.get(k) for k in ("net_pnl_pct", "max_drawdown", "turnover", "trade_count",
                                       "hold_decisions", "activity_status", "spearman")}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--algorithm", action="append")
    parser.add_argument("--steps", type=int, default=4096)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--risk", default="default", choices=research.RISK_PROFILES)
    args = parser.parse_args()
    frame, lots, hashes = load(args.archive)
    algorithms = args.algorithm or [s.algorithm_id for s in registry.available_algorithms()]
    val = datetime(2026, 2, 1, tzinfo=UTC)
    test = datetime(2026, 3, 1, tzinfo=UTC)
    print(json.dumps({"archive_files_sha256": hashes, "rows": frame.height,
                      "instruments": len(lots), "risk": args.risk, "train_end": str(val),
                      "validation_end": str(test), "test_end": "2026-08-31"}), flush=True)
    for algorithm in algorithms:
        try:
            with patch.object(T, "manifest_summary", return_value={"interval_min": 60}):
                resolved, request = research.resolve_automatic(research.PreflightRequest(
                    dataset="archive", algorithms=[algorithm], auto_training=True,
                    budget="quick", device="cpu", risk_profile=args.risk, buy_bps="0", sell_bps="3", slippage_bps=2))
            graph = G.FeatureGraph.from_dict(request["graph"])
            portfolio = algorithm in research.PORTFOLIO_ALGORITHMS
            panel = T.build_panel(frame, feature_ids=request["feature_ids"], graph=graph,
                                  horizon_bars=6, use_cache=False, interval_min=60,
                                  lots_by_instrument=lots, policy_observations_only=portfolio)
            train_mask = panel.frame["ts"].lt(val - timedelta(hours=6)).to_numpy()
            valid_mask = (panel.frame["ts"].ge(val) & panel.frame["ts"].lt(test - timedelta(hours=6))).to_numpy()
            test_mask = panel.frame["ts"].ge(test).to_numpy()
            if portfolio:
                config = RT.config_from_request({**request, "total_timesteps": args.steps})
                raw, volumes = RT.dense_arrays(panel)
                norm, _ = RT.normalize_features(panel, raw, train_indices=np.flatnonzero(train_mask))
                rules = TradingRules(rebalance_bars=1, min_hold_bars=0, min_weight_band=0, turnover_daily_cap=0)
                def env(mask):
                    steps = np.unique(panel.step_index[mask])
                    return RT._env(RT.window_of(panel, norm, volumes, steps), RT.env_config(config, panel), rules)
                model = rl.PolicyAdapter(algorithm, params={"n_steps": 256, "batch_size": 64, "n_epochs": 4}
                                         if algorithm == "PPO" else {"batch_size": 64})
                model.fit(env(train_mask), total_timesteps=args.steps, seed=args.seed, eval_env=env(valid_mask))
                result = rl.evaluate_policy(model, env(test_mask), seed=args.seed)
            else:
                config = T.config_from_request({**request, "seed": args.seed})
                # Fixed defaults: no search or selection using the test rows.
                train_mask &= panel.frame["label_available_at"].lt(val).to_numpy()
                fold = Fold(0, np.flatnonzero(train_mask), np.flatnonzero(test_mask))
                result = T.run_fold(algorithm, panel=panel, fold=fold, config=config,
                                    dataset_hash="", graph_hash="").metrics
            print(json.dumps({"algorithm": algorithm, "seed": args.seed, "metrics": metrics(result)}, default=str), flush=True)
        except Exception as exc:
            print(json.dumps({"algorithm": algorithm, "error": f"{type(exc).__name__}: {exc}"}), flush=True)


if __name__ == "__main__":
    main()
