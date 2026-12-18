"""Fit net first-exit returns only on strictly earlier sessions."""

import numpy as np

from .scalp import exit_price


def context(a, i):
    o, h, low, c, v = a[:i].transpose(2, 0, 1)
    r = c[-1] / o[-1] - 1
    width = h[-1] / low[-1] - 1
    mid = np.sum((c + h + low) * v / 3, axis=0) / np.maximum(1, v.sum(0))
    return np.column_stack(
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


def net_sessions(days, split, hold, take, stop=0.004, sell=0.0003, slip=0.0002, seed=17, available=None):
    """The feature prefix ends before the actual (possibly delayed) entry."""
    from catboost import CatBoostRegressor

    if not 0 < split < len(days):
        raise ValueError("invalid split")
    samples = []
    labels = []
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
            x = context(day, prefix)
            if d < split:
                samples.append(x)
                labels.append(outcomes(day, i, hold, take, stop, sell, slip))
            else:
                queries.append(x)
                slots.append((d - split, i - 1))
    if not queries or not labels or np.ptp(np.concatenate(labels)) == 0:
        raise ValueError("insufficient variation")
    model = CatBoostRegressor(
        iterations=100,
        depth=4,
        learning_rate=0.05,
        l2_leaf_reg=10,
        random_seed=seed,
        verbose=False,
        allow_writing_files=False,
        thread_count=1,
    )
    model.fit(np.vstack(samples), np.concatenate(labels))
    prediction = model.predict(np.vstack(queries), thread_count=1).reshape(len(slots), -1)
    for (d, i), pred in zip(slots, prediction, strict=True):
        sessions[d][1][i] = np.where(pred > 2, np.minimum(5, 3 + 2 * (pred - 2) / 13), 0)
    return sessions
