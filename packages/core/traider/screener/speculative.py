"""Cross-sectional high-activity selection from completed sessions only."""

import numpy as np


def screen(history, k=6):
    """Last 21 completed daily OHLCV rows, shaped [day, asset, 5].

    Returns selected indices in score order and ten explanatory features.
    Missing histories are excluded before ranking. Volume is relative only.
    """
    h = np.asarray(history, dtype=float)
    if h.ndim != 3 or h.shape[2] != 5 or len(h) < 21 or k < 1:
        raise ValueError("need 21 completed OHLCV rows")
    h = h[-21:]
    ok = np.isfinite(h).all((0, 2)) & (h > 0).all((0, 2))
    ok &= (h[:, :, 1] >= h[:, :, 2]).all(0)
    ids = np.flatnonzero(ok)
    if not len(ids):
        return ids, np.empty((0, 10))
    o, high, low, c, volume = h[:, ids].transpose(2, 0, 1)
    ret = np.diff(np.log(c), axis=0)
    vol = np.std(np.clip(ret, -0.15, 0.15), axis=0)
    width = np.median((high - low)[-10:] / o[-10:], axis=0)
    surge = np.log(volume[-1] / np.median(volume[:-1], axis=0))

    def rank(x):
        return ((x[:, None] > x).sum(1) + 0.5 * (x[:, None] == x).sum(1)) / len(x)

    score = 0.4 * rank(vol) + 0.35 * rank(width) + 0.25 * rank(surge)
    strength = np.mean(np.log(c[-10:] / o[-10:]), axis=0)
    trend = ret.sum(axis=0)
    breadth = np.full(len(ids), np.mean(trend > 0))
    z = (c[-1] - c[-20:].mean(0)) / np.maximum(c[-20:].std(0), 1e-8)
    x = np.stack([ret[-1], ret[-5:].sum(0), trend, width, z, strength, surge, breadth, score, vol], axis=1)
    order = np.argsort(-score, kind="stable")
    # Exclude flat instruments and isolated corporate-action discontinuities.
    valid = (vol >= 0.01) & (width >= 0.012) & (np.abs(ret).max(0) < 0.30)
    pick = order[valid[order]][:k]
    return ids[pick], x[pick]


def risk_weights(action, vol):
    """Six changing candidate slots plus one cash action."""
    a = np.clip(np.asarray(action, float), 0.0, 1.0)
    if a.shape != (len(vol) + 1,) or not np.isfinite(a).all():
        raise ValueError("invalid action")
    conviction = np.maximum(0.0, a[:-1] - 0.35)
    target = np.minimum(0.12, 0.0025 / np.maximum(np.asarray(vol), 0.01))
    w = target * conviction / 0.65 * (1.0 - a[-1])
    return w * min(1.0, 0.60 / max(1e-12, w.sum()))
