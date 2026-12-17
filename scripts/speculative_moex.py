"""Research-only replay of daily speculative baskets, with zero overnight holdings."""

import csv
import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path

import gymnasium as gym
import numpy as np
import torch
from annual_moex import CFG, END, RANK, RL, SEED, START, gate, rankings, replay
from stable_baselines3 import PPO, SAC, TD3
from stable_baselines3.common.noise import NormalActionNoise

from traider.screener.speculative import risk_weights, screen


def data(root):
    hashes = {}

    def read(name):
        b = (root / (name + ".csv")).read_bytes()
        hashes[name] = hashlib.sha256(b).hexdigest()
        return csv.DictReader(b.decode("utf-8-sig").splitlines())

    lots = {r["ticker"]: int(r["lot_size"]) for r in read("instruments")}
    names = sorted(lots)
    tables = []
    for name in names:
        rows = {}
        for row in read(name):
            day = row["datetime_msk"][:10]
            if row["session"] == "REGULAR" and "2023-09-04" <= day < END:
                if day in rows:
                    raise ValueError("duplicate")
                rows[day] = [float(row[key]) for key in ("open", "high", "low", "close", "volume")]
        tables.append(rows)
    dates = np.array(sorted(set.union(*(set(t) for t in tables))))
    a = np.array([[t.get(d, [np.nan] * 5) for t in tables] for d in dates])
    ids = []
    features = []
    for i in range(21, len(dates)):
        j, f = screen(a[i - 21 : i])
        # Empty slots stay in cash. Missing future quotes never replace a candidate.
        ids.append(np.pad(j, (0, 6 - len(j)), constant_values=-1))
        features.append(np.pad(f, ((0, 6 - len(j)), (0, 0))))
    return dates[21:], a[21:], np.array(ids), np.array(features), names, [lots[n] for n in names], hashes


class Basket(gym.Env):
    """Each action is valid for one day; portfolio and reward reset to cash daily."""

    def __init__(self, z, v, y):
        self.z = z.astype("float32").reshape(len(z), -1)
        self.v = v
        self.y = y
        self.action_space = gym.spaces.Box(0.0, 1.0, shape=(7,), dtype=np.float32)
        self.observation_space = gym.spaces.Box(-6.0, 6.0, shape=(self.z.shape[1],), dtype=np.float32)

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        self.i = int(self.np_random.integers(len(self.z)))
        return self.z[self.i], {}

    def step(self, action):
        i = self.i
        w = risk_weights(action, self.v[i])
        pnl = w @ self.y[i]
        reward = 100 * (np.log1p(pnl) - 0.25 * max(0.0, -pnl))
        return np.zeros_like(self.z[i]), reward, True, False, {}


def actions(name, z, v, y, fit):
    env = Basket(z[:fit], v[:fit], y[:fit])
    params = dict(seed=SEED, device="cpu", gamma=0.0, policy_kwargs={"net_arch": [64, 64]})
    if name == "PPO":
        params.update(n_steps=256, n_epochs=5, batch_size=64, clip_range=0.15)
    else:
        params.update(buffer_size=16384, learning_starts=512, batch_size=128)
        if name == "TD3":
            params.update(action_noise=NormalActionNoise(np.zeros(7), np.full(7, 0.1)))
        else:
            params.update(ent_coef=0.003)
    policy = {"PPO": PPO, "SAC": SAC, "TD3": TD3}[name]("MlpPolicy", env, **params)
    policy.learn(total_timesteps=8192)
    a, _ = policy.predict(z[fit:].reshape(len(z) - fit, -1).astype("float32"), deterministic=True)
    return a


def main(root, group):
    torch.set_num_threads(1)
    days, bars, ids, x, names, lots, hashes = data(root)
    cut = int(np.searchsorted(days, START))
    fit = cut - 40
    if group not in ("rank", "RL"):
        raise ValueError("expected rank or RL")
    if fit < 180 or len(days) - cut < 240 or len(set(days[cut:].astype("datetime64[M]"))) != 12:
        raise ValueError("short sample")
    cfg = replace(CFG, n_instruments=len(names), instrument_ids=tuple(names), lots=tuple(lots))
    op = bars[:, :, 0]
    close = bars[:, :, 3]
    valid = np.isfinite(op) & (op > 0)
    if np.any(valid & (~np.isfinite(close) | (close <= 0))):
        raise ValueError("missing liquidation price")
    t = np.arange(len(days))[:, None]
    allowed = (ids >= 0) & valid[t, ids]
    gross = np.where(allowed, close[t, ids] / op[t, ids] - 1, 0.0)
    net = np.where(allowed, gross - 0.0002 - 0.0005 * (1 + gross), 0.0)
    z = np.clip((x - x[:fit].mean((0, 1))) / np.maximum(x[:fit].std((0, 1)), 1e-6), -6, 6)
    result = dict(
        hashes=hashes,
        train=[days[0], days[fit - 1], fit],
        test=[days[cut], days[-1], len(days) - cut],
        selected={n: int(np.sum(ids[cut:] == i)) for i, n in enumerate(names)},
        unfilled=int(((ids[cut:] >= 0) & ~allowed[cut:]).sum()),
        models={},
    )
    for name in ["Basket", *RANK] if group == "rank" else RL:
        if name == "Basket":
            a = np.ones((len(days) - fit, 7))
            a[:, -1] = 0
        elif name in RL:
            a = actions(name, z, x[:, :, -1], net, fit)
        else:
            score = rankings(name, z, x, gross, fit)[fit:]
            # Only top three ranks; rules require their directional trigger.
            order = np.argsort(np.argsort(-score, axis=1, kind="stable"), axis=1)
            select = order < 3
            if name in ("Momentum", "MeanReversion", "Ridge"):
                select &= score > 0
            a = np.column_stack([select.astype(float), np.zeros(len(order))])
        weights = np.array([risk_weights(u, v) for u, v in zip(a, x[fit:, :, -1], strict=True)])
        weights *= allowed[fit:]
        shadow = (weights * net[fit:]).sum(1)
        mask = gate(shadow, x[fit:, 0, 7])
        w = np.zeros_like(op[cut:])
        valid_slots = ids[cut:] >= 0
        row, col = np.where(valid_slots)
        w[row, ids[cut:][row, col]] = weights[40:][row, col]
        summary = {}
        for mode, targets in [("raw", w), ("filtered", w * mask[40:, None])]:
            summary[mode] = replay(cfg, targets, op[cut:], close[cut:], days[cut:])
        result["models"][name] = summary
        print(name, summary["filtered"]["net_pct"], file=sys.stderr, flush=True)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
