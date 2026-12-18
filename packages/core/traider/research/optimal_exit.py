"""Finite horizon fitted Q iteration for the flat/long decision at each hour."""

import numpy as np


def estimator(kind, seed):
    if kind == "trees":
        from sklearn.ensemble import ExtraTreesRegressor

        return ExtraTreesRegressor(
            n_estimators=50, min_samples_leaf=55, max_depth=7, n_jobs=1, random_state=seed
        )
    if kind == "boost":
        from catboost import CatBoostRegressor

        return CatBoostRegressor(
            depth=4,
            iterations=55,
            l2_leaf_reg=12,
            learning_rate=0.05,
            random_seed=seed,
            thread_count=1,
            verbose=False,
            allow_writing_files=False,
        )
    if kind == "ridge":
        from sklearn.linear_model import Ridge
        from sklearn.pipeline import make_pipeline
        from sklearn.preprocessing import StandardScaler

        return make_pipeline(StandardScaler(), Ridge(alpha=150))
    raise ValueError(kind)


def fit(x, bars, kind, seed):
    """Fit the gross value of owning the next bar relative to remaining flat.

    Liquidation is mandatory at close. Round-trip friction is charged once
    upon opening. Holding avoids paying this friction again.
    """
    days, slots, n, _ = x.shape
    future = np.zeros((days, n))
    models = []
    for t in reversed(range(slots)):
        start = bars[:, t + 2, :, 0]
        end = bars[:, t + 3, :, 0] if t + 1 < slots else bars[:, t + 2, :, 3]
        valid = np.isfinite(x[:, t]).all(-1) & (start > 0) & (end > 0)
        # One may wait or exit, so only positive continuation value is retained.
        # Exit occupies this slot. A new trade can start at the following slot.
        target = 10000 * np.log(end / start) + future
        model = estimator(kind, seed + t)
        model.fit(x[:, t][valid], target[valid].clip(-350, 350))
        q = np.full_like(start, -np.inf)
        q[valid] = model.predict(x[:, t][valid])
        flat = np.maximum(0, q.max(1) - 7)
        future = np.maximum(q, 0) - flat[:, None]
        models.append(model)
    return list(reversed(models))


def forecast(models, x):
    q = np.full(x.shape[:-1], -np.inf)
    for t, model in enumerate(models):
        ok = np.isfinite(x[:, t]).all(-1)
        if ok.any():
            q[:, t][ok] = model.predict(x[:, t][ok])
    return q


def replay(q, days, names, lots, bars, margin, slip=0.0002):
    if len(days) != len(q) or q.shape[1] != 6 or q.shape[2] != len(names):
        raise ValueError("unaligned market panel")
    nav = peak = 1e6
    fees = dd = wins = trades = 0
    events = []
    for scores, day, tape in zip(q, days, bars, strict=True):
        held = None
        for t in range(7):
            if t == 6 and held is None:
                break
            j = held if held is not None else int(scores[t].argmax())
            quote = tape[2 + t, j, 0] if t < 6 else tape[-1, j, 3]
            edge = float(scores[t, j]) if t < 6 and np.isfinite(scores[t, j]) else None
            event = dict(day=str(day), hour=12 + t, ticker=names[j], value_bp=edge)
            if held is None:
                if edge is None or edge <= margin:
                    event.update(action="wait", reason="no_quote" if edge is None else "below_entry")
                elif not np.isfinite(quote) or quote <= 0:
                    event.update(action="skip", reason="missing_open")
                else:
                    qty = int(nav / (quote * (1 + slip) * lots[j])) * int(lots[j])
                    if qty:
                        paid = qty * quote * (1 + slip)
                        fees += qty * quote * slip
                        held = j
                        event.update(action="buy", quantity=qty, price=float(quote), reason="above_entry")
                    else:
                        event.update(action="skip", reason="lot")
            else:
                if not np.isfinite(quote) or quote <= 0:
                    raise ValueError("missing liquidation quote")
                if t == 6 or edge is None or edge <= 0:
                    received = qty * quote * (1 - slip) * 0.9997
                    pnl = received - paid
                    nav += pnl
                    trades += 1
                    wins += int(pnl > 0)
                    fees += qty * quote - received
                    event.update(
                        action="sell",
                        price=float(quote),
                        quantity=qty,
                        net=round(pnl, 2),
                        reason="close" if t == 6 else "no_edge",
                    )
                    held = None
                else:
                    event.update(action="hold", reason="positive_continuation")
            equity = nav if held is None else nav - paid + qty * quote
            peak = max(peak, equity)
            dd = min(dd, equity / peak - 1)
            event["equity"] = round(equity, 2)
            events.append(event)
    return dict(
        pct=round(100 * (nav / 1e6 - 1), 4),
        max_dd=round(dd * 100, 3),
        trades=trades,
        wins=wins,
        fees=round(fees, 2),
        events=events,
    )
