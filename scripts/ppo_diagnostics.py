"""Post-run attribution and causal comparator policies for the archive check."""
from collections import Counter, defaultdict

import numpy as np


def attribution(env):
    """Cash-flow identity by symbol at final mark; no change to simulation."""
    flows = defaultdict(float)
    costs = defaultdict(float)
    entries = defaultdict(int)
    held = defaultdict(int)
    exit_reasons = Counter()
    forward = []
    relative = []
    for fill in env.history():
        ticker = fill["instrument_id"]
        buy = fill["side"].lower() == "buy"
        flows[ticker] += float(fill["notional"]) * (-1 if buy else 1)
        costs[ticker] += float(fill["cost"])
        held[ticker] += int(fill["quantity"]) * (1 if buy else -1)
        if buy:
            entries[ticker] += 1
            t = int(fill["executed_at"])
            j = env._instrument_ids().index(ticker)
            end = t + 1
            if end <= env.end_step and env.sessions[t] == env.sessions[end]:
                mask = env.available[t] & env.available[end] & (env.prices[t] > 0) & (env.prices[end] > 0)
                if mask[j]:
                    r = env.prices[end, mask] / env.prices[t, mask] - 1
                    own = env.prices[end, j] / env.prices[t, j] - 1
                    forward.append(own)
                    relative.append(own - np.mean(r))
        else:
            exit_reasons[fill["reason"]] += 1
    for ticker, qty in held.items():
        mark = env._state.last_price(ticker)
        if mark is not None:
            flows[ticker] += qty * float(mark)
    rows = sorted([dict(ticker=k, gross=round(v, 2), costs=round(costs[k], 2),
                        net=round(v-costs[k], 2), buys=entries[k]) for k,v in flows.items()],
                  key=lambda row: row["net"])
    exposure = [v for v in env._exposure_history if v is not None]
    return dict(gross_before_costs=round(sum(flows.values()), 2),
                net_attributed=round(sum(flows.values())-sum(costs.values()), 2),
                mean_exposure=float(np.mean(exposure)) if exposure else None,
                buy_count=sum(entries.values()), exit_reasons=dict(exit_reasons),
                next_bar_sample=len(forward),
                next_bar_mean=float(np.mean(forward)) if forward else None,
                next_bar_relative=float(np.mean(relative)) if relative else None,
                skip_reasons=dict(Counter(str(row.get("reason")) for row in env.skipped_events())),
                per_symbol=rows)


class Comparator:
    """One-symbol masked entries with identical execution and six-bar deadline."""
    def __init__(self, env, mode, seed):
        self.env = env
        self.mode = mode
        self.rng = np.random.default_rng(seed)

    def predict(self, obs, deterministic=True):
        from traider.research.rl import categorical_action, hierarchical_action
        b = self.env
        n = b.n_instruments
        t = b._step
        candidates = np.flatnonzero(b.available[t] & b.tradable[t])
        if self.mode == "cash" or t < 3 or not candidates.size:
            return np.zeros(b.config.n_actions)
        candidates = candidates[b.available[t-3,candidates] & (b.prices[t-3,candidates] > 0)]
        if not candidates.size:
            return np.zeros(b.config.n_actions)
        weights = b._current_weights()
        candidates = candidates[weights[candidates] < b.config.max_position_weight - 0.001]
        if not candidates.size:
            return np.zeros(b.config.n_actions)
        if self.mode == "random":
            j = self.rng.choice(candidates)
        else:
            r = b.prices[t,candidates] / b.prices[t-3,candidates] - 1
            j = candidates[np.argmax(r if self.mode == "momentum" else -r)]
        # Match the architecture's target shape. The continuous baseline
        # concentrates on one selected stock; categorical uses its own action.
        if b.config.hierarchical:
            return hierarchical_action(6*int(j), obs, n, (b.config.max_position_weight,
                        b.config.max_gross_exposure,b.config.max_positions))
        if b.config.categorical:
            return categorical_action(j, n)
        target = np.zeros(b.config.n_actions)
        target[j] = b.config.max_position_weight
        if b.config.memory_lags:
            target[-1] = 1
        return target


class EntryConfidence:
    """Optional entry abstention using operation probability margin, not win probability."""
    def __init__(self, adapter, margin):
        self.adapter = adapter
        self.margin = float(margin)
        self.buy_margins = []
        self.rejected = 0

    def predict(self, obs, deterministic=True):
        import torch
        from traider.research.rl import hierarchical_action
        policy = self.adapter.model.policy
        with torch.no_grad():
            tensor, _ = policy.obs_to_tensor(obs)
            probs = policy.get_distribution(tensor).distribution.probs
            actions, groups = policy.choice_from_probabilities(probs)
            action = int(actions.item())
            n = self.adapter.config.n_instruments
            if action < 6*n and action % 6 < 3:
                margin = float((groups[0,0] - groups[0,1:].max()).item())
                self.buy_margins.append(margin)
                if margin < self.margin:
                    self.rejected += 1
                    return np.zeros(n+2)
        return hierarchical_action(action, obs, n, policy.risk)

    def summary(self):
        return dict(entry_choices=len(self.buy_margins), rejected=self.rejected,
                    mean_margin=float(np.mean(self.buy_margins)) if self.buy_margins else None)


def stable_feature_mask(panel, raw, opens, train_mask, *, limit=6):
    """Select features using two disjoint TRAIN segments only; no external model."""
    from scipy.stats import rankdata
    from traider.research.rl_trainer import step_sessions

    steps = np.unique(panel.step_index[train_mask])
    owned = set(map(int, steps))
    sessions = step_sessions(panel)
    halves = np.array_split(steps, 2)
    scores = []
    for half in halves:
        per_feature = [[] for _ in panel.feature_ids]
        allowed = set(map(int, half))
        for t in half:
            t = int(t)
            end = t+1
            if end not in allowed or end not in owned or sessions[t] != sessions[end]:
                continue
            mask = panel.available[t] & panel.tradable[t] & panel.available[end] & panel.tradable[end]
            mask &= np.isfinite(opens[end]) & (opens[end] > 0) & (panel.prices[end] > 0)
            if mask.sum() < 5:
                continue
            y = rankdata(panel.prices[end, mask]/opens[end, mask]-1)
            y -= y.mean()
            yn = np.linalg.norm(y)
            if not yn:
                continue
            for j, values in enumerate(raw[t, mask].T):
                if not np.isfinite(values).all():
                    continue
                x = rankdata(values)
                x -= x.mean()
                xn = np.linalg.norm(x)
                if xn:
                    per_feature[j].append(float(x @ y / (xn * yn)))
        scores.append(np.array([np.mean(v) if v else 0 for v in per_feature]))
    a,b = scores
    consistent = (a*b > 0) & (np.minimum(abs(a),abs(b)) >= .005)
    ranked = sorted(np.flatnonzero(consistent), key=lambda j: -min(abs(a[j]), abs(b[j])))
    # Collapse redundant columns, score on training cells only.
    sample = panel.matrix[train_mask]
    chosen = []
    for j in ranked:
        if any(abs(np.corrcoef(sample[:,j],sample[:,k])[0,1]) >= .995 for k in chosen):
            continue
        chosen.append(int(j))
        if len(chosen) >= limit:
            break
    keep = np.zeros(len(a), dtype=bool)
    keep[chosen] = True
    if not keep.any():
        raise ValueError("no stable train features")
    return keep, {panel.feature_ids[j]: [float(a[j]),float(b[j])] for j in chosen}
