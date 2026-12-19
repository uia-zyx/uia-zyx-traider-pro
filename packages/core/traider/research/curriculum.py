"""Revisit loss-making train sessions with fresh on-policy trajectories."""

from itertools import pairwise

import numpy as np

from .rl import DecisionEnv, PortfolioEnv, policy_action


def review(model, env, seed, examples=None):
    obs, _ = env.reset(seed=seed)
    losses = {}
    for t in range(env.start_step, env.end_step):
        action = policy_action(model, obs, env.n_instruments)
        if examples is not None and env.decision_mask[t]:
            # Mark decision-time information only. Outcome labels start AFTER
            # execution, end inside train and never span a session boundary.
            start = t + max(1, env.config.latency_steps)
            end = start + 1
            if end <= env.end_step and env.sessions[t] == env.sessions[end]:
                allowed = (
                    env.tradable[t]
                    & env.available[t]
                    & env.available[start]
                    & env.available[end]
                    & env.tradable[start]
                    & env.tradable[end]
                    & (env.prices[start] > 0)
                    & (env.prices[end] > 0)
                )
                if allowed.any():
                    y = np.zeros_like(env.prices[t])
                    y[allowed] = (
                        env.prices[end, allowed] / env.prices[start, allowed]
                        - 1
                        - float(env.config.cost_model.round_trip_cost)
                    )
                    if np.isfinite(y).all():
                        examples.append((int(env.sessions[t]), obs.copy(), y))
        nav = float(env._state.equity())
        obs, _, done, truncated, _ = env.step(action)
        key = int(env.sessions[t])
        losses[key] = losses.get(key, 0.0) + np.log(max(1e-12, float(env._state.equity()) / max(nav, 1e-12)))
        if done or truncated:
            break
    return losses


def schedule(env, returns, seed):
    t = np.arange(env.start_step, env.end_step)
    ids = env.sessions[t]
    edges = np.r_[0, np.flatnonzero(ids[1:] != ids[:-1]) + 1, len(t)]
    windows = []
    for left, right in pairwise(edges):
        first = int(t[left])
        last = min(int(t[right - 1]) + 1, env.end_step)
        if last - first >= 2 and env.decision_mask[first:last].any():
            windows.append((first, last, int(ids[left])))
    if len(windows) < 2:
        return [], []
    hard = sorted((w for w in windows if returns.get(w[2], 0) < 0), key=lambda w: returns[w[2]])[
        : max(1, len(windows) // 4)
    ]
    if not hard:
        return [], []
    rng = np.random.default_rng(seed)
    rng.shuffle(windows)
    order = []
    for i, w in enumerate(windows):
        order.extend([w, hard[i % len(hard)]])
    return order, [w[2] for w in hard]


class ReviewEpisodes(DecisionEnv):
    def __init__(self, env, windows):
        base = PortfolioEnv(
            start_step=env.start_step,
            end_step=env.end_step,
            features=env.features,
            prices=env.prices,
            available=env.available,
            tradable=env.tradable,
            config=env.config,
            volumes=env.volumes,
            opens=env.opens,
            lows=env.lows,
            decision_mask=env.decision_mask,
            sessions=env.sessions,
            rules=env.rules,
            costs=env.costs,
        )
        super().__init__(base)
        self.windows = windows
        self.pointer = 0

    def reset(self, *, seed=None, options=None):
        self.base.start_step, self.base.end_step, _ = self.windows[self.pointer % len(self.windows)]
        self.pointer += 1
        return super().reset(seed=seed, options=options)


def contrast(model, examples, hard, seed):
    """Auxiliary actor update on observed next-bar net returns, including cash."""
    import torch

    if not examples or not hard:
        return 0
    encoder = model.policy.mlp_extractor
    optimizer = torch.optim.Adam(encoder.parameters(), lr=0.00015)
    rng = np.random.default_rng(seed)
    ids = np.array([row[0] for row in examples])
    bad = np.isin(ids, hard)
    if not bad.any():
        return 0
    order = rng.permutation(np.r_[np.arange(len(ids)), np.flatnonzero(bad)])[:8192]
    for j in range(0, len(order), 64):
        batch = [examples[k] for k in order[j : j + 64]]
        obs = torch.as_tensor(np.stack([o for _, o, _ in batch]), device=model.device, dtype=torch.float32)
        y = torch.as_tensor(np.stack([v for _, _, v in batch]), device=model.device, dtype=torch.float32)
        mean = encoder.forward_actor(obs)
        risky = mean[:, :-1] * (1 - mean[:, -1:])
        payoff = (risky * (100 * y).clamp(-5, 5)).sum(1)
        loss = -payoff.mean()
        optimizer.zero_grad()
        loss.backward()
        torch.nn.utils.clip_grad_norm_(encoder.parameters(), 0.5)
        optimizer.step()
    return len(order)


def train(model, env, budget, seed, callback):
    import torch

    if env.config.memory_lags:
        return train_temporal(model, env, budget, seed, callback)

    rollout = model.n_steps
    first = max(rollout, (budget * 3 // 5 // rollout) * rollout)
    first = min(first, budget)
    model.learn(total_timesteps=first, progress_bar=False)
    if callback is not None:
        callback.init_callback(model)
        callback.num_timesteps = model.num_timesteps
        callback.checkpoint()
    examples = []
    before = review(model, env, seed, examples)
    windows, hard = schedule(env, before, seed)
    reviewed = contrast(model, examples, hard, seed)
    model.set_env(ReviewEpisodes(env, windows) if windows else DecisionEnv(env), force_reset=True)
    remaining = budget - model.num_timesteps
    if remaining > 0:
        with torch.no_grad():
            model.policy.log_std.clamp_(max=-3.3)
        model.ent_coef = 0.0
        model.learn(
            total_timesteps=remaining, reset_num_timesteps=False, progress_bar=False, callback=callback
        )
    if callback is not None:
        callback.num_timesteps = model.num_timesteps
        callback.checkpoint()
    selected = getattr(callback, "_traider_best", None) or model
    after = review(selected, env, seed)
    return dict(
        exploration_steps=first,
        correction_steps=max(0, model.num_timesteps - first),
        review_sessions=len(hard),
        contrast_samples=reviewed,
        hard_net_before=float(np.expm1(sum(before[k] for k in hard))),
        hard_net_after=float(np.expm1(sum(after[k] for k in hard))),
        loss_days_before=sum(int(v < 0) for v in before.values()),
        loss_days_after=sum(int(v < 0) for v in after.values()),
        repeated_losses=sum(int(after.get(k, 0) < 0) for k in hard),
    )


def train_temporal(model, env, budget, seed, callback):
    """Three PPO phases using fresh rollouts only. No regression targets."""
    import torch

    from . import audit

    rollout = model.n_steps
    first = max(rollout, (budget // 2 // rollout) * rollout)
    second = (max(0, budget - first) * 2 // 3 // rollout) * rollout
    stages = []

    def learn(name, count, target, exploration, reset=False):
        if count <= 0:
            return
        model.set_env(target, force_reset=True)
        with torch.no_grad():
            if hasattr(model.policy, "log_std"):
                model.policy.log_std.clamp_(max=exploration)
        # Do not suppress exploration between phases when validation has
        # detected a collapsed inactive policy.
        recovering = callback is not None and getattr(callback, "_inactive_checks", 0) > 0
        model.ent_coef = 0.02 if recovering else 0.005 if name == "exploration" else 0.002
        if recovering and hasattr(model.policy, "log_std"):
            with torch.no_grad():
                model.policy.log_std.clamp_(min=-1.8, max=-0.7)
        start = model.num_timesteps
        audit.record("curriculum_stage", stage=name, budget=count)
        audit.message(f"Этап обучения · {dict(exploration='Исследование', correction='Повтор ошибок', portfolio='Портфель')[name]} · {count} шагов")
        if callback is not None:
            callback._since_improvement = 0
        model.learn(total_timesteps=count, reset_num_timesteps=reset, progress_bar=False, callback=callback)
        if callback is not None:
            callback.init_callback(model)
            callback.num_timesteps = model.num_timesteps
            callback.checkpoint()
        stages.append({"phase": name, "steps": model.num_timesteps - (0 if reset else start)})

    learn("exploration", first, DecisionEnv(env), -1.5, reset=True)
    before = review(model, env, seed)
    windows, hard = schedule(env, before, seed)
    learn("correction", second, ReviewEpisodes(env, windows) if windows else DecisionEnv(env), -2.7)
    learn("portfolio", budget - model.num_timesteps, DecisionEnv(env), -3.1)
    selected = getattr(callback, "_traider_best", None) or model
    after = review(selected, env, seed)
    return dict(
        stages=stages,
        exploration_steps=first,
        correction_steps=second,
        review_sessions=len(hard),
        contrast_samples=0,
        hard_net_before=float(np.expm1(sum(before[k] for k in hard))),
        hard_net_after=float(np.expm1(sum(after[k] for k in hard))),
        loss_days_before=sum(int(v < 0) for v in before.values()),
        loss_days_after=sum(int(v < 0) for v in after.values()),
        repeated_losses=sum(int(after.get(k, 0) < 0) for k in hard),
    )
