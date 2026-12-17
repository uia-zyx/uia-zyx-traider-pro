"""Frozen cross-sectional entry filter. Inputs and estimates use basis points."""
import numpy as np


def percentiles(scores, steps, usable):
    """Within-time midranks. A constant score cannot identify a leader."""
    out = np.zeros(len(scores))
    rows = np.flatnonzero(usable & np.isfinite(scores))
    if not len(rows):
        return out
    idx = rows[np.lexsort((scores[rows], steps[rows]))]
    t, x = steps[idx], scores[idx]
    new = t[1:] != t[:-1]
    starts = np.flatnonzero(np.r_[True, new])
    lengths = np.diff(np.r_[starts, len(idx)])
    ties = np.flatnonzero(np.r_[True, new | (x[1:] != x[:-1])])
    counts = np.diff(np.r_[ties, len(idx)])
    mid = np.repeat(ties + counts / 2, counts)
    p = (mid - np.repeat(starts, lengths)) / np.repeat(lengths, lengths)
    has_signal = np.repeat(x[starts] != x[starts + lengths - 1], lengths)
    out[idx] = np.where(has_signal, p, 0)
    return out


def estimate(scores, steps, columns, prices, tradable, days, rows, horizon, cost, latency):
    """Hold until the planned horizon for labels, never read beyond calibration.

    Require both absolute edge after costs and outperformance vs the cross-section.
    Daily averages downweight overlapping horizons. The haircut is a heuristic,
    not a confidence guarantee.
    """
    scores = np.asarray(scores, dtype=float).reshape(-1)
    result = np.zeros_like(scores)
    info = dict(status="insufficient", accepted=0, cost_bps=round(cost, 5),
                buffer_bps=5, bins=[], version=1)
    if not len(rows):
        return result, info
    usable = tradable[steps, columns] & np.isfinite(scores)
    p = percentiles(scores, steps, usable)
    bucket = np.minimum((5*p).astype(int), 4)
    t = steps[rows]
    last = int(t.max())
    allowed = np.zeros(len(prices), bool)
    allowed[t] = True
    stats = {}
    valid = rows[(t + latency + horizon <= last) & usable[rows] & (p[rows] > 0)]
    if not len(valid):
        return result, info
    t, j = steps[valid], columns[valid]
    start, end = t + latency, t + latency + horizon
    a, b = prices[start, j], prices[end, j]
    ok = (allowed[start] & allowed[end] & (days[t] == days[end]) & tradable[start, j]
          & tradable[end, j] & np.isfinite(a) & np.isfinite(b) & (a > 0) & (b > 0))
    for k in np.flatnonzero(ok):
        stats.setdefault(int(t[k]), []).append((bucket[valid[k]], (b[k]/a[k]-1)*10000))
    per_day = [{} for _ in range(5)]
    for moment, samples in stats.items():
        if len(samples) < 3:
            continue
        avg = sum(y for _, y in samples)/len(samples)
        for group, y in samples:
            per_day[group].setdefault(days[moment], []).append((y, y-avg))
    for group, daily in enumerate(per_day):
        record = dict(group=group, days=len(daily), eligible=False)
        info["bins"].append(record)
        if len(daily) < 20:
            continue
        if info["status"] == "insufficient":
            info["status"] = "blocked"
        data = np.array([np.mean(values, axis=0) for values in daily.values()])
        gross, relative = data.mean(axis=0)
        conservative = gross-data[:, 0].std(ddof=1)/np.sqrt(len(data))
        record.update(gross_bp=float(gross), relative_bp=float(relative),
                      conservative_bp=float(conservative))
        # Never invert a ranker because its weakest bucket did well.
        if group >= 3 and relative > 0 and conservative > cost + info["buffer_bps"]:
            use = (bucket == group) & usable
            result[use] = p[use]
            record["eligible"] = True
            info["accepted"] += 1
            info["status"] = "active"
    return result, info


def price_rule(prices, kind, lookback, threshold=1.5):
    """Output at t depends only on the trailing price window ending at t."""
    window = int(lookback)
    if window < 1:
        raise ValueError("lookback")
    x = np.asarray(prices, dtype=float)
    out = np.zeros_like(x)
    if len(x) <= window:
        return out
    past = np.lib.stride_tricks.sliding_window_view(x, window+1, axis=0)
    good = np.isfinite(past).all(-1) & (past > 0).all(-1)
    if kind == "Momentum":
        with np.errstate(divide="ignore", invalid="ignore"):
            score = past[..., -1]/past[..., 0]-1
    elif kind == "MeanReversion":
        basis = past[..., :-1]
        sd = basis.std(axis=-1)
        z = (basis.mean(axis=-1)-past[..., -1])/np.maximum(sd, 1e-12)
        score = np.where((sd > 1e-12) & (z >= threshold), z, 0)
    else:
        raise ValueError(kind)
    out[window:] = np.where(good, score, 0)
    return out
