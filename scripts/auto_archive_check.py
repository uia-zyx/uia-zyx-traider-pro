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
                                       "fees_paid", "commission_paid", "slippage_paid", "hold_decisions", "activity_status", "spearman")}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--algorithm", action="append")
    parser.add_argument("--steps", type=int, default=4096)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--risk", default="default", choices=research.RISK_PROFILES)
    parser.add_argument("--tune-execution", action="store_true")
    parser.add_argument("--ppo-architecture", choices=("hrm", "hrm_context", "hierarchical", "attention", "temporal", "categorical"), default="hrm")
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--drawdown-objective", choices=("incremental", "maximum"), default="incremental")
    parser.add_argument("--hold-bars", type=int, default=None)
    parser.add_argument("--confidence-search", action="store_true")
    parser.add_argument("--next-open", action="store_true")
    parser.add_argument("--stable-features", action="store_true")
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
                if algorithm == "PPO":
                    request["params"]["architecture"] = args.ppo_architecture
                config = RT.config_from_request({**request, "total_timesteps": args.steps})
                raw, volumes = RT.dense_arrays(panel)
                norm, _ = RT.normalize_features(panel, raw, train_indices=np.flatnonzero(train_mask))
                rules = TradingRules(rebalance_bars=config.rebalance_bars, min_hold_bars=config.min_hold_bars,
                                     min_weight_band=config.min_weight_band, turnover_daily_cap=config.turnover_daily_cap)
                from dataclasses import replace
                ohlc = {}
                if args.next_open:
                    aligned_candles = panel.frame.select("ts", "instrument_id").join(
                        frame.select("ts", "instrument_id", "open", "low"),
                        on=["ts", "instrument_id"], how="left", maintain_order="left")
                    if aligned_candles.height != panel.height:
                        raise ValueError("OHLC alignment is not one-to-one")
                    for col in ("open", "low"):
                        dense = np.full(panel.prices.shape, np.nan)
                        dense[panel.step_index, panel.step_instrument] = aligned_candles[col].to_numpy()
                        ohlc[col] = dense
                if args.stable_features:
                    if not args.next_open:
                        raise ValueError("--stable-features currently requires --next-open")
                    from ppo_diagnostics import stable_feature_mask
                    keep, feature_scores = stable_feature_mask(panel, raw, ohlc["open"], train_mask)
                    norm = np.where(keep, norm, 0)
                    print(json.dumps({"train_only_features": feature_scores}), flush=True)
                def env(mask):
                    steps = np.unique(panel.step_index[mask])
                    window = RT.window_of(panel, norm, volumes, steps)
                    cfg = replace(RT.env_config(config, panel), drawdown_objective=args.drawdown_objective,
                                  **({"max_hold_bars": args.hold_bars} if args.hold_bars is not None else {}))
                    if args.next_open:
                        sl = slice(window.start, window.end+1)
                        return rl.build_env(features=window.features, prices=window.prices,
                            available=window.available, tradable=window.tradable, volumes=window.volumes,
                            opens=ohlc["open"][sl], lows=ohlc["low"][sl], config=cfg, rules=rules,
                            sessions=window.sessions, decision_mask=window.decision_mask)
                    return RT._env(window, cfg, rules)
                model = rl.PolicyAdapter(algorithm, params={"architecture": config.params.get("architecture"), "n_steps": 256, "batch_size": 64, "n_epochs": 4}
                                         if algorithm == "PPO" else {"batch_size": 64})
                model.fit(env(train_mask), total_timesteps=args.steps, seed=args.seed, eval_env=env(valid_mask))
                if args.tune_execution:
                    from dataclasses import asdict, replace
                    base = rules
                    candidates = [base, replace(base, rebalance_bars=2, min_weight_band=0.03),
                                  replace(base, rebalance_bars=3, min_weight_band=0.05)]
                    scores = []
                    for rules in candidates:
                        v = rl.evaluate_policy(model, env(valid_mask), seed=args.seed)
                        scores.append(v["net_pnl_pct"] - 0.25 * abs(v["max_drawdown"]) if v["trade_count"] else -np.inf)
                        print(json.dumps({"validation": metrics(v), "rules": asdict(rules)}, default=str), flush=True)
                    selected = int(np.argmax(scores))
                    if not np.isfinite(scores[selected]):
                        print(json.dumps({"warning": "no_active_validation_candidate"}), flush=True)
                    rules = candidates[selected]
                    print(json.dumps({"selected": asdict(rules)}, default=str), flush=True)
                selected_model = model
                chosen_margin = None
                if args.confidence_search and algorithm == "PPO":
                    from ppo_diagnostics import EntryConfidence
                    margins = [0.0, 0.10, 0.20]
                    ranking = []
                    for margin in margins:
                        wrapper = EntryConfidence(model, margin)
                        v = rl.evaluate_policy(wrapper, env(valid_mask), seed=args.seed)
                        ranking.append(v["net_pnl_pct"] - 0.25 * abs(v["max_drawdown"]) if v["trade_count"] else -np.inf)
                        print(json.dumps({"confidence_validation": margin, "metrics": metrics(v),
                                          "confidence":wrapper.summary()}), flush=True)
                    chosen_margin = margins[int(np.argmax(ranking))]
                    selected_model = EntryConfidence(model, chosen_margin)
                    print(json.dumps({"chosen_margin":chosen_margin}), flush=True)
                test_env = env(test_mask)
                result = rl.evaluate_policy(selected_model, test_env, seed=args.seed)
                if chosen_margin is not None:
                    print(json.dumps({"confidence_test": selected_model.summary(), "margin":chosen_margin}), flush=True)
                if args.diagnose:
                    from ppo_diagnostics import attribution, Comparator
                    print(json.dumps({"attribution": attribution(test_env),
                                      "training": model.diagnostics}, default=str), flush=True)
                    for mode in ("cash", "random", "momentum", "reversal"):
                        comparison = env(test_mask)
                        measured = rl.evaluate_policy(Comparator(comparison, mode, args.seed), comparison, seed=args.seed)
                        print(json.dumps({"comparator": mode, "metrics": metrics(measured),
                                          "attribution": attribution(comparison)}, default=str), flush=True)
                if args.tune_execution:
                    rules = base
                    baseline = result if selected == 0 and chosen_margin in (None, 0.0) else rl.evaluate_policy(model, env(test_mask), seed=args.seed)
                    print(json.dumps({"base_test": metrics(baseline), "policy": model.diagnostics.get("architecture"),
                                      "steps": args.steps, "seed": args.seed, "drawdown_objective": args.drawdown_objective}, default=str), flush=True)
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
