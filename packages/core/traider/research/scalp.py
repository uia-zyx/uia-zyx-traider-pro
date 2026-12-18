"""Intraday long-only diagnostic. No gateway, order or account dependencies."""

from collections import Counter

import numpy as np


def released_prefixes(ready, starts):
    """Emit the newest continuous prefix once, even for out-of-order publication."""
    prefix = [0] * len(starts)
    j = 0
    for i in range(1, len(starts)):
        old = j
        while j < i and ready[j] <= starts[i]:
            j += 1
        if j > old:
            prefix[i] = j
    return prefix


def signals(a):
    """OHLCV [time, instrument, field]. Score uses only the completed prefix."""
    o, h, low, c, v = a.transpose(2, 0, 1)
    if (
        not np.isfinite(a).all()
        or (a[:, :, :4] <= 0).any()
        or (v < 0).any()
        or (low > np.minimum(o, c)).any()
        or (h < np.maximum(o, c)).any()
    ):
        raise ValueError("invalid OHLCV")
    typical = (h + low + c) / 3
    vwap = np.cumsum(typical * v, 0) / np.maximum(1, v.cumsum(0))
    location = (c - low) / np.maximum(1e-10, h - low)
    rel = np.zeros_like(c, dtype=float)
    for i in range(1, len(a)):
        rel[i] = v[i] / np.maximum(1, np.mean(v[max(0, i - 12) : i], axis=0))
    momentum = c / o - 1
    score = (
        (c > vwap).astype(float)
        + (location >= 0.7)
        + (rel >= 1.2)
        + (momentum >= 0.002)
        + (c > np.roll(h, 1, axis=0))
    )
    score[(momentum <= 0) | (v <= 0)] = 0
    score[0] = 0
    return score


def exit_price(bar, entry, take, stop):
    o, h, low, c, _ = bar
    floor = entry * (1 - stop)
    ceiling = entry * (1 + take)
    if o <= floor:
        return o, "stop"
    if o >= ceiling:
        return ceiling, "target"
    if low <= floor:
        return floor, "stop"
    if h >= ceiling:
        return ceiling, "target"
    return c, "hold"


def simulate(sessions, lots, hold, take=0.005, stop=0.004, focus=False, sell=0.0003, slip=0.0002):
    if (
        hold < 1
        or not 0.005 <= take <= 0.05
        or not 0 < stop <= 0.05
        or not 0 <= sell <= 0.01
        or not 0 <= slip <= 0.01
        or min(lots) < 1
    ):
        raise ValueError("invalid configuration")
    cash = 1_000_000.0
    peak = cash
    worst = fees = 0.0
    wins = trades = singles = days = 0
    reasons = Counter()
    for session in sessions:
        a, s = session[:2]
        sizes = session[2] if len(session) > 2 else None
        if sizes is not None and (
            sizes.shape != s.shape or not np.isfinite(sizes).all() or (sizes < 0).any() or (sizes > 1).any()
        ):
            raise ValueError("invalid size")
        if len(a) < 3:
            continue
        days += 1
        day_start = cash
        positions = {}
        locked = False
        for i in range(2, len(a)):
            prev = s[i - 1]
            ranked = np.argsort(-prev, kind="stable")
            picks = [int(j) for j in ranked if prev[j] >= 3 and j not in positions]
            if not locked and picks:
                single = (
                    focus
                    and not positions
                    and prev[picks[0]] >= 5
                    and (len(picks) == 1 or prev[picks[1]] < 5)
                )
                for j in picks:
                    if len(positions) >= (1 if single else 4):
                        break
                    price = a[i, j, 0]
                    unit = price * (1 + slip)
                    cap = cash if single else min(cash, day_start * 0.25)
                    if sizes is not None:
                        cap *= float(sizes[i - 1, j])
                    qty = int(cap / (unit * lots[j])) * lots[j]
                    if not qty:
                        continue
                    cash -= qty * unit
                    fees += qty * price * slip
                    positions[j] = (i, price, qty)
                    singles += int(single)
            nav = cash
            for j, (start, entry, qty) in list(positions.items()):
                px, reason = exit_price(a[i, j], entry, take, stop)
                if reason == "hold" and i - start + 1 < hold and i < len(a) - 1:
                    nav += qty * px
                    continue
                if reason == "hold":
                    reason = "time"
                proceeds = qty * px * (1 - slip) * (1 - sell)
                cash += proceeds
                nav += proceeds
                fees += qty * px - proceeds
                trades += 1
                wins += int(proceeds > qty * entry * (1 + slip))
                reasons[reason] += 1
                del positions[j]
            peak = max(peak, nav)
            worst = min(worst, nav / peak - 1)
            locked = locked or nav <= day_start * 0.98
        if positions:
            raise RuntimeError("overnight position")
    return dict(
        days=days,
        trades=trades,
        wins=wins,
        concentrated=singles,
        costs=round(float(fees), 2),
        net=round(float(cash - 1e6), 2),
        pct=round(float(cash / 1e4 - 100), 5),
        drawdown=round(float(worst * 100), 5),
        exits=dict(reasons),
    )
