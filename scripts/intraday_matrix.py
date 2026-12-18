"""Research only. Joint horizon-conditioned policies, chronological holdout."""

import csv
import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
from annual_moex import CFG, NAMES, RANK, RL, gate, rankings, replay
from speculative_moex import actions

from traider.research.baselines import SKLEARN_ALGORITHMS, build_baseline
from traider.screener.speculative import screen

UNIVERSE = [*NAMES, "SMLT", "MTLR", "MTLRP", "RUAL", "VKCO", "PIKK", "AFKS", "TRNFP"]


def load(root):
    hashes = {}

    def read(name):
        raw = (root / (name + ".csv")).read_bytes()
        hashes[name] = hashlib.sha256(raw).hexdigest()
        return csv.DictReader(raw.decode("utf-8-sig").splitlines())

    lots = {r["ticker"]: int(r["lot_size"]) for r in read("instruments")}
    keys = None
    assets = []
    for name in UNIVERSE:
        rows = {}
        for r in read(name):
            ts = r["datetime_msk"]
            if r["session"] != "REGULAR" or not "2025-08" <= ts < "2026-09" or not 10 <= int(ts[11:13]) < 18:
                continue
            if ts in rows:
                raise ValueError("duplicate")
            rows[ts] = [float(r[k]) for k in ("open", "high", "low", "close", "volume")]
        if keys is None:
            keys = sorted(rows)
        if sorted(rows) != keys:
            raise ValueError("unaligned")
        assets.append([rows[k] for k in keys])
    a = np.asarray(assets).transpose(1, 0, 2)
    if not np.isfinite(a).all() or (a[:, :, :4] <= 0).any():
        raise ValueError("bad quote")
    dates = sorted({k[:10] for k in keys})
    if [(k[:10], int(k[11:13])) for k in keys] != [(d, h) for d in dates for h in range(10, 18)]:
        raise ValueError("partial session")
    cfg = replace(
        CFG,
        n_instruments=len(UNIVERSE),
        instrument_ids=tuple(UNIVERSE),
        lots=tuple(lots[n] for n in UNIVERSE),
    )
    return np.array(dates), a.reshape(len(dates), 8, len(UNIVERSE), 5), cfg, hashes


def candidates(history):
    # First completed hour today vs same time on preceding days.
    o, h, lo, c, v = history.transpose(3, 0, 1, 2)
    past = np.stack([o[:-1, 0], h[:-1].max(1), lo[:-1].min(1), c[:-1, -1], v[:-1].sum(1)], axis=-1)
    ids, features = screen(past)
    vol_ratio = v[-1, 0] / np.maximum(1, np.median(v[:-1, 0], axis=0))
    impulse = c[-1, 0] / o[-1, 0] - 1
    gap = o[-1, 0] / c[-2, -1] - 1
    location = (c[-1, 0] - lo[-1, 0]) / np.maximum(h[-1, 0] - lo[-1, 0], 1e-8) - 0.5
    breakout = c[-1, 0] / h[-6:-1].max((0, 1)) - 1
    extra = np.stack([impulse, gap, location, np.log1p(vol_ratio), breakout], axis=1)
    return np.pad(ids, (0, 6 - len(ids)), constant_values=-1), np.pad(
        np.column_stack([features, extra[ids]]), ((0, 6 - len(ids)), (0, 0))
    )


def main(root, group):
    dates, bars, cfg, hashes = load(root)
    pairs = [candidates(bars[i - 21 : i + 1]) for i in range(21, len(dates))]
    ids = np.array([p[0] for p in pairs])
    base = np.array([p[1] for p in pairs])
    dates = dates[21:]
    # Signal at end of 10:00 bar. Execute next open and hold h full hours.
    op = bars[21:, 1, :, 0]
    close = bars[21:, 1:7, :, 3]
    x = np.repeat(base, 6, axis=0)
    x = np.concatenate(
        [x, np.broadcast_to(np.tile(np.arange(1, 7), len(base))[:, None, None], (*x.shape[:2], 1))], axis=2
    )
    gross = np.take_along_axis(close / op[:, None, :] - 1, ids[:, None, :], axis=2)
    gross = np.where(ids[:, None, :] >= 0, gross, 0.0).reshape(-1, 6)
    net = np.where(np.repeat(ids >= 0, 6, axis=0), gross - 0.0002 - 0.0005 * (1 + gross), 0.0)
    cut = int(np.searchsorted(dates, "2026-03-01"))
    fit = (cut - 40) * 6
    if fit < 360 or len(dates) - cut < 100:
        raise ValueError("short history")
    z = np.clip((x - x[:fit].mean((0, 1))) / np.maximum(x[:fit].std((0, 1)), 1e-6), -6, 6)
    result = dict(
        hashes=hashes,
        train=[dates[0], dates[fit // 6 - 1]],
        shadow=[dates[fit // 6], dates[cut - 1]],
        test=[dates[cut], dates[-1], len(dates) - cut],
        models={},
    )
    scores = []
    for name in (
        [*RANK, *SKLEARN_ALGORITHMS, "Consensus", "Breakout", "Reclaim", "Basket"] if group == "rank" else RL
    ):
        if name in RL:
            a = actions(name, z, x[:, :, 9], net, fit)
        else:
            if name in RANK:
                score = rankings(name, z, x, gross, fit)[fit:]
                if name in ("Ridge", "LightGBM", "CatBoost"):
                    scores.append(score)
            elif name in SKLEARN_ALGORITHMS:
                y = np.clip(gross[:fit], -0.1, 0.1)
                y = (y - y.mean(axis=1, keepdims=True)) * 10000
                model = build_baseline(name)
                model.fit(z[:fit].reshape(-1, z.shape[-1]), y.ravel(), indices=np.arange(y.size))
                score = model.predict(z[fit:].reshape(-1, z.shape[-1])).reshape(-1, 6)
            elif name == "Consensus":
                score = np.mean([np.argsort(np.argsort(s, axis=1), axis=1) for s in scores], axis=0) - 3
            elif name == "Breakout":
                score = np.where((x[fit:, :, 13] > np.log(2)) & (x[fit:, :, 12] > 0.2), x[fit:, :, 14], 0.0)
            elif name == "Reclaim":
                score = np.where((x[fit:, :, 11] < -0.003) & (x[fit:, :, 12] > 0.15), x[fit:, :, 10], 0.0)
            else:
                score = np.ones_like(net[fit:])
            chosen = (
                np.isfinite(score)
                if name in SKLEARN_ALGORITHMS or name in ("Ridge", "LightGBM", "CatBoost")
                else score > 0
            )
            if name != "Basket":
                chosen &= np.argsort(np.argsort(-score, axis=1, kind="stable"), axis=1) < 3
            a = np.column_stack([chosen.astype(float), np.zeros(len(chosen))])
        # Continuous sleeve, without a hard 35% action floor.
        weights = np.minimum(0.12, 0.0025 / np.maximum(x[fit:, :, 9], 0.01)) * a[:, :-1] * (1 - a[:, -1:])
        weights *= np.minimum(1, 0.60 / np.maximum(1e-12, weights.sum(1, keepdims=True)))
        weights *= np.repeat(ids[fit // 6 :] >= 0, 6, axis=0)
        trail = (weights * net[fit:]).sum(1).reshape(-1, 6)
        result["models"][name] = {}
        row, col = np.where(ids[cut:] >= 0)
        for h in range(6):
            active = gate(trail[:, h], base[fit // 6 :, 0, 7])[40:]
            w = np.zeros_like(op[cut:])
            w[row, ids[cut:][row, col]] = weights.reshape(-1, 6, 6)[40:, h][row, col]
            records = {}
            for mode, target in [("raw", w), ("filtered", w * active[:, None])]:
                m = replay(cfg, target, op[cut:], close[cut:, h], dates[cut:])
                m.pop("year_above_200")
                records[mode] = m
            result["models"][name][str((h + 1) * 60)] = records
        print(name, file=sys.stderr, flush=True)
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    if sys.argv[2] not in ("rank", "RL"):
        raise ValueError("rank or RL")
    main(Path(sys.argv[1]), sys.argv[2])
