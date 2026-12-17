"""One-year diagnostic on daily MOEX data. Research only; no broker or order API."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import numpy as np
from moex_hourly_audit import CFG, NAMES, SEED

from traider.research import rl
from traider.research.baselines import RidgeModel
from traider.research.execution import ExecutionState
from traider.research.gbdt import fit_gbdt

START = "2025-09-01"
END = "2026-09-01"
STEPS = 16384
RANK = ("Ridge", "Momentum", "MeanReversion", "LightGBM", "CatBoost")
RL = ("PPO", "SAC", "TD3")


def load(root):
    hashes = {}

    def read(name):
        raw = (root / (name + ".csv")).read_bytes()
        hashes[name] = hashlib.sha256(raw).hexdigest()
        return csv.DictReader(raw.decode("utf-8-sig").splitlines())

    lots = {r["ticker"]: int(r["lot_size"]) for r in read("instruments")}
    tables = []
    for name in NAMES:
        table = {}
        for r in read(name):
            day = date.fromisoformat(r["datetime_msk"][:10]).isoformat()
            if r["session"] != "REGULAR" or not "2023-09-04" <= day < END:
                continue
            if day in table:
                raise ValueError("duplicate")
            table[day] = (float(r["open"]), float(r["close"]))
        tables.append(table)
    common = sorted(set.intersection(*(set(t) for t in tables)))
    if any([s for s in sorted(t) if s >= START] != [s for s in common if s >= START] for t in tables):
        raise ValueError("unmatched test days")
    p = np.array([[t[d] for t in tables] for d in common])
    if not (np.isfinite(p) & (p > 0)).all():
        raise ValueError("invalid price")
    return np.array(common), p[:, :, 0], p[:, :, 1], [lots[n] for n in NAMES], hashes


def features(op, close):
    # At day d use only d-1 and earlier. Price jumps are clipped in features, never in P&L.
    past = np.lib.stride_tricks.sliding_window_view(close[:-1], 61, axis=0)
    ret = np.clip(np.diff(np.log(past), axis=-1), -0.15, 0.15)
    vol = np.maximum(0.004, ret[:, :, -20:].std(-1))
    mom = [ret[:, :, -k:].sum(-1) / vol / np.sqrt(k) for k in (1, 5, 20, 60)]
    z = (past[:, :, -1] - past[:, :, -20:].mean(-1)) / np.maximum(past[:, :, -20:].std(-1), 1e-8)
    intraday = np.clip(np.log(close[:-1] / op[:-1]), -0.15, 0.15)
    strength = np.lib.stride_tricks.sliding_window_view(intraday, 20, axis=0)[41:].mean(-1) / vol
    breadth = np.broadcast_to(np.mean(mom[2] > 0, axis=1, keepdims=True), vol.shape)
    market = np.broadcast_to(np.median(mom[1], axis=1, keepdims=True), vol.shape)
    relative = mom[2] - np.median(mom[2], axis=1, keepdims=True)
    return np.stack([*mom, z, strength, relative, breadth, market, vol], axis=2)


def allocate(scores, vol, gross=0.7):
    # Respect selected order before caps. Never redistribute capped residual to lower ranks.
    chosen = np.argsort(-scores, kind="stable")[:8]
    chosen = chosen[scores[chosen] > 0]
    w = np.zeros(len(scores))
    if len(chosen):
        size = np.clip(0.02 / vol[chosen], 0.5, 2)
        w[chosen] = np.minimum(0.12, gross * size / size.sum())
    return w


class Session(rl.PortfolioEnv):
    """Only one discretionary action per session. Advance through both fills."""

    def action_to_targets(self, action):
        if self._step % 2:
            return np.zeros(self.n_instruments)
        return allocate(np.asarray(action[:-1]), self.vol[self._step // 2], 0.70 * (1 - float(action[-1])))

    def step(self, action):
        _, r1, done, _, _ = super().step(action)
        if done:
            raise RuntimeError("missing close")
        obs, r2, done, trunc, info = super().step(np.zeros_like(action))
        if any(self._state.positions.values()):
            raise RuntimeError("overnight exposure")
        return obs, r1 + r2, done, trunc, info


def environment(cfg, z, vol, op, close, previous):
    from traider.research.trading_rules import TradingRules

    prices = np.empty((2 * len(op) + 1, op.shape[1]))
    prices[0] = previous
    prices[1::2] = op
    prices[2::2] = close
    x = np.zeros((*prices.shape, z.shape[-1]))
    x[:-1:2] = z
    env = Session(
        features=x,
        prices=prices,
        available=prices > 0,
        tradable=prices > 0,
        config=cfg,
        sessions=np.arange(len(prices)) // 2,
        rules=TradingRules(rebalance_bars=1, min_weight_band=0, min_hold_bars=0),
    )
    env.vol = vol
    return env


def rankings(name, z, x, y, split):
    _, n, f = z.shape
    if name == "Momentum":
        return x[:, :, 2]
    if name == "MeanReversion":
        return np.where(x[:, :, 4] < -1.5, -x[:, :, 4], 0.0)
    matrix = z.reshape(-1, f)
    rows = np.arange(split * n)
    target = np.clip(y[:split], -0.1, 0.1)
    target = target - target.mean(axis=1, keepdims=True)
    if name == "Ridge":
        model = RidgeModel(alpha=50.0)
        model.fit(matrix[rows], target.ravel(), indices=rows)
    else:
        params = (
            {"n_estimators": 120, "num_leaves": 15, "learning_rate": 0.03}
            if name == "LightGBM"
            else {"iterations": 120, "depth": 4, "learning_rate": 0.03}
        )
        model = fit_gbdt(
            name, matrix[rows], target.ravel(), indices=rows, groups=rows // n, params=params, seed=SEED
        )
    return model.predict(matrix).reshape(-1, n)


def gate(shadow, market):
    # Begin only after 40 settled shadow sessions. Updates never use today's outcome.
    active = np.zeros(len(shadow), bool)
    for i in range(40, len(shadow)):
        trail = shadow[i - 40 : i]
        active[i] = trail.mean() > trail.std() / np.sqrt(40) and market[i] >= 0.5
    return active


def replay(cfg, weights, op, close, dates):
    state = ExecutionState(
        instrument_ids=list(cfg.instrument_ids),
        lots=list(cfg.lots),
        costs=cfg.cost_model,
        cash=cfg.cost_model.initial_cash,
    )
    series = [float(state.equity())]
    monthly = {}
    for i, (w, o, c, d) in enumerate(zip(weights, op, close, dates, strict=True)):
        if not (np.isfinite(w).all() and w.min() >= 0 and w.max() <= 0.120001 and w.sum() <= 0.700001):
            raise ValueError("risk limit")
        for side, prices, target in [(0, o, w), (1, c, np.zeros_like(w))]:
            quotes = {
                n: v for n, v in zip(cfg.instrument_ids, prices, strict=True) if np.isfinite(v) and v > 0
            }
            state.mark(quotes)
            orders = state.plan(targets=dict(zip(cfg.instrument_ids, target, strict=True)), prices=quotes)
            for intent in orders:
                state.execute(intent, step=2 * i + side, price=quotes[intent.instrument_id], volume=None)
        if any(state.positions.values()):
            raise RuntimeError("not flat")
        nav = float(state.equity())
        monthly.setdefault(str(d[:7]), [series[-1], nav])[1] = nav
        series.append(nav)
    x = np.array(series)
    return dict(
        net_pct=round(100 * (x[-1] / x[0] - 1), 6),
        final_rub=round(x[-1], 2),
        drawdown_pct=round(100 * min(x / np.maximum.accumulate(x) - 1), 6),
        fills=len(state.fill_log),
        fees_rub=float(state.fees_paid),
        monthly_pct={k: round((end / start - 1) * 100, 6) for k, (start, end) in monthly.items()},
        months_above_20=sum(end > start * 1.2 for start, end in monthly.values()),
        year_above_200=bool(x[-1] > 3 * x[0]),
    )


def main():
    import torch

    torch.set_num_threads(1)
    ap = argparse.ArgumentParser()
    ap.add_argument("folder", type=Path)
    ap.add_argument("model", choices=[*RL, "rank"])
    args = ap.parse_args()
    dates, op, close, lots, digests = load(args.folder)
    x = features(op, close)
    previous = close[60].copy()
    dates, op, close = dates[61:], op[61:], close[61:]
    cut = int(np.searchsorted(dates, START))
    split = cut - 40
    if split < 180 or len(set(dates[cut:].astype("datetime64[M]"))) != 12:
        raise ValueError("short window")
    fit = x[:split]
    z = np.clip((x - fit.mean((0, 1))) / np.maximum(fit.std((0, 1)), 1e-8), -5, 5)
    vol = x[:, :, -1]
    cfg = replace(CFG, lots=tuple(lots), n_features=x.shape[-1])
    y = close / op - 1
    result = dict(
        hashes=digests,
        train=[dates[0], dates[split - 1], split],
        shadow=[dates[split], dates[cut - 1], 40],
        test=[dates[cut], dates[-1], len(dates) - cut],
        models={},
    )
    for name in RANK if args.model == "rank" else [args.model]:
        if name in RL:
            agent = rl.PolicyAdapter(name)
            agent.fit(
                environment(cfg, z[:split], vol[:split], op[:split], close[:split], previous),
                total_timesteps=STEPS,
                seed=SEED,
            )
            env = environment(cfg, z[split:], vol[split:], op[split:], close[split:], close[split - 1])
            obs, _ = env.reset()
            targets = []
            for _ in dates[split:]:
                action = agent.predict(obs, deterministic=True)
                targets.append(env.action_to_targets(action))
                obs, _, _, _, _ = env.step(action)
            w = np.asarray(targets)
        else:
            score = rankings(name, z, x, y, split)
            w = np.array([allocate(sc, v) for sc, v in zip(score[split:], vol[split:], strict=True)])
        # Estimate historical hypothetical net return per unit NAV, before lot rounding.
        shadow = np.sum(w * (y[split:] - 0.0002 - 0.0005 * (1 + y[split:])), axis=1)
        active = gate(shadow, x[split:, 0, 7])
        result["models"][name] = {
            mode: replay(cfg, target[40:], op[cut:], close[cut:], dates[cut:])
            for mode, target in [("raw", w), ("filtered", w * active[:, None])]
        }
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
