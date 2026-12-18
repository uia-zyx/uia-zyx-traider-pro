"""Rank every local symbol on one common, published 21-bar clock."""

import numpy as np


def activity(tapes):
    # Input maps published timestamp to OHLCV. Never compare stale bars to fresh ones.
    clock = sorted({t for tape in tapes.values() for t in tape})[-21:]
    rows = []
    if len(clock) == 21:
        for key, tape in tapes.items():
            if not all(t in tape for t in clock):
                continue
            a = np.asarray([tape[t] for t in clock], dtype=float)
            o, h, low, c, v = a.T
            if (
                not np.isfinite(a).all()
                or (a <= 0).any()
                or (h < np.maximum(o, c)).any()
                or (low > np.minimum(o, c)).any()
            ):
                continue
            r = np.diff(np.log(c))
            if np.max(np.abs(r)) > 0.30:
                continue
            rows.append(
                dict(
                    instrument_id=key,
                    change=float(100 * (c[-1] / c[-2] - 1)),
                    width=float(100 * np.median((h - low) / o)),
                    volume=float(v[-1] / np.median(v[:-1])),
                    volatility=float(100 * np.std(r)),
                    turnover_proxy=float(np.median(c * v)),
                    trend=[float(p) for p in c],
                )
            )
    for row in rows:

        def rank(field, current=row):
            values = np.array([r[field] for r in rows])
            return float(np.mean(values < current[field]) + 0.5 * np.mean(values == current[field]))

        row["score"] = round(
            100 * (0.30 * rank("volatility") + 0.30 * rank("width")
                   + 0.20 * rank("volume") + 0.20 * rank("turnover_proxy")), 1
        )
    return dict(
        as_of=clock[-1] if clock else None,
        total=len(tapes),
        rows=sorted(rows, key=lambda r: (-r["score"], r["instrument_id"])),
    )
