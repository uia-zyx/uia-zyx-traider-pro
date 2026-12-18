"""Fit net first-exit returns only on strictly earlier sessions."""

import numpy as np

from .scalp import exit_price


def context(a, i, extended=False):
    o, h, low, c, v = a[:i].transpose(2, 0, 1)
    r = c[-1] / o[-1] - 1
    width = h[-1] / low[-1] - 1
    mid = np.sum((c + h + low) * v / 3, axis=0) / np.maximum(1, v.sum(0))
    base = np.column_stack(
        [
            r,
            r - np.median(r),
            width,
            c[-1] / o[0] - 1,
            c[-1] / np.where(mid > 0, mid, c[-1]) - 1,
            (c[-1] - low[-1]) / np.maximum(1e-10, h[-1] - low[-1]),
            c[-1] / h[:-1].max(0) - 1,
            np.log1p(v[-1] / np.maximum(1, v[:-1].mean(0))),
            np.full_like(r, i),
            np.full_like(r, np.mean(r > 0)),
        ]
    )

    if not extended:
        return base
    prev = np.vstack([o[:1], c[:-1]])
    tr = np.maximum(h, prev) - np.minimum(low, prev)
    span = h[-1] - low[-1]
    scale = np.maximum(span, 1e-10)
    delta = np.diff(c, axis=0)[-14:]
    movement = np.abs(delta).sum(0)
    # Expanding within this session until 14 complete observations exist.
    rsi = 0.5 + 0.5 * delta.sum(0) / np.maximum(movement, 1e-10)
    return np.column_stack(
        [
            base,
            tr[-14:].mean(0) / c[-1],
            rsi,
            (h[-1] - np.maximum(o[-1], c[-1])) / scale,
            (np.minimum(o[-1], c[-1]) - low[-1]) / scale,
            c[-1] / low[:-1].min(0) - 1,
            o[-1] / c[-2] - 1,
            tr[-1] / np.maximum(tr[:-1].mean(0), 1e-10),
        ]
    )


def outcomes(a, i, hold, take, stop, sell, slip):
    values = []
    for tape in a[i : i + hold].transpose(1, 0, 2):
        price = tape[0, 0]
        for bar in tape:
            px, why = exit_price(bar, price, take, stop)
            if why != "hold":
                break
        values.append(1e4 * (px * (1 - slip) * (1 - sell) / (price * (1 + slip)) - 1))
    return np.asarray(values)


def net_sessions(
    days,
    split,
    hold,
    take,
    stop=0.004,
    sell=0.0003,
    slip=0.0002,
    seed=17,
    available=None,
    strategy="CatBoost",
    steps=2048,
    extended=False,
):
    """The feature prefix ends before the actual (possibly delayed) entry."""
    from .overlays import ENSEMBLE_SEEDS, ENSEMBLES, aggregate, base_model, overlay

    if not 0 < split < len(days):
        raise ValueError("invalid split")
    samples = []
    labels = []
    days_seen = []
    queries = []
    slots = []
    sessions = []
    for d, day in enumerate(days):
        if d >= split:
            sessions.append((day, np.zeros(day.shape[:2])))
        for i in range(2, len(day)):
            prefix = i if available is None else available[d][i]
            if prefix < 2:
                continue
            if prefix > i:
                raise ValueError("future observation")
            x = context(day, prefix, extended)
            if d < split:
                samples.append(x)
                days_seen.extend([d] * len(x))
                labels.append(outcomes(day, i, hold, take, stop, sell, slip))
            else:
                queries.append(x)
                slots.append((d - split, i - 1))
    if not queries or not labels or np.ptp(np.concatenate(labels)) == 0:
        raise ValueError("insufficient variation")
    x, y, q = np.vstack(samples), np.concatenate(labels), np.vstack(queries)
    if strategy in ENSEMBLES:
        forecasts = [base_model(s).fit(x, y).predict(q, thread_count=1) for s in ENSEMBLE_SEEDS]
        adjusted = aggregate(forecasts, strategy)
        sizing = np.ones_like(adjusted)
    else:
        model = base_model(seed).fit(x, y)
        base = model.predict(q, thread_count=1)
        adjusted, sizing = overlay(strategy, x, y, q, base, np.asarray(days_seen), seed, steps)
    for (d, i), pred, size in zip(
        slots, adjusted.reshape(len(slots), -1), sizing.reshape(len(slots), -1), strict=True
    ):
        sessions[d][1][i] = np.where((pred > 2) & (size > 0), 3 + 2 * (pred - 2) / 13, 0)
        if strategy not in ("CatBoost", *ENSEMBLES):
            if len(sessions[d]) == 2:
                sessions[d] = (*sessions[d], np.zeros_like(sessions[d][1]))
            sessions[d][2][i] = size
    return sessions
