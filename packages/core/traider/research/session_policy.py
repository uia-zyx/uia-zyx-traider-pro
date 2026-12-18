"""Finite-horizon, long-only session policies. One position or cash.

Enumeration is feasible under the price-taker assumption. A chosen trade
consumes one or more slots. Cash consumes one slot, preserving later options.
Only train trajectories enter the policy-gradient recursion.
"""

import torch
from torch import nn
from torch.nn import functional as F

from .memory_policy import WindowActor


def values(probs, rewards, duration):
    """Expected future value under the frozen policy, with zero overnight value."""
    days, slots, _ = rewards.shape
    v = rewards.new_zeros(days, slots + 1)
    q = torch.empty_like(rewards)
    for t in reversed(range(slots)):
        q[:, t] = rewards[:, t] + v.gather(1, (t + duration[:, t]).clamp_max(slots))
        v[:, t] = (q[:, t] * probs[:, t]).sum(-1)
    return q, v[:, :slots]


def session_inputs(windows, mask):
    """Scale intraday features independently per window and add time to close."""
    b, s, n, t, _ = windows.shape
    clock = torch.linspace(1, 1 / s, s, device=windows.device).view(1, s, 1, 1, 1).expand(b, s, n, t, 1)
    recent = windows[..., 1]
    cum = recent.cumsum(-1)
    relative = (
        recent.masked_fill(~mask[..., None], 0).sum(2, keepdim=True)
        / mask.sum(2, keepdim=True).clamp_min(1)[..., None]
    )
    return torch.cat(
        (windows, clock, (recent - relative).unsqueeze(-1), (cum - cum[..., -1:]).clamp(-5, 5).unsqueeze(-1)),
        dim=-1,
    )


class SessionActor(WindowActor):
    def __init__(self):
        super().__init__(11, "gru", 16)
        self.hit = nn.Linear(16, 3)

    def forward(self, x, valid):
        tokens = self.encode(x, valid)
        scores = self.actor(tokens[:, :-1])
        hit = self.hit(tokens[:, :-1])
        reserve = self.reserve(tokens[:, -1])
        return torch.cat((scores.masked_fill(~valid[:, :, None], -1e9).flatten(1), reserve), 1), hit.flatten(
            1
        )


@torch.no_grad()
def predict(model, x, valid, mode):
    rows = []
    for a, b in zip(x.flatten(0, 1).split(128), valid.flatten(0, 1).split(128), strict=True):
        scores, hit = model(a, b)
        if mode == "net":
            scores[:, :-1] += 0.12 * (hit.sigmoid() - 0.5)
            scores[:, -1] = 0
        rows.append(scores.cpu())
    return torch.cat(rows).reshape(*valid.shape[:2], -1)


def train(x, valid, rewards, duration, mode, seed, epochs=20):
    """Yield snapshots. Callers must score them on separate validation days."""
    if mode not in ("ppo", "net"):
        raise ValueError("unknown policy")
    torch.manual_seed(seed)
    model = SessionActor()
    opt = torch.optim.AdamW(model.parameters(), lr=0.0015, weight_decay=0.01)
    # Net log-return in percentage points, clipped only for fitting.
    reward = rewards.clamp(-2, 3)
    for epoch in range(1, epochs + 1):
        for batch in torch.randperm(len(x)).split(16):
            w = x[batch].flatten(0, 1)
            mask = valid[batch].flatten(0, 1)
            r = reward[batch]
            with torch.no_grad():
                old = model(w, mask)[0].softmax(-1).reshape_as(r)
                q, v = values(old, r, duration[batch])
                adv = (q - v[..., None]).flatten(0, 1)
                old = old.flatten(0, 1)
            tradable = mask.repeat_interleave(3, dim=1)
            if not tradable.any():
                continue
            for _ in range(2 if mode == "ppo" else 1):
                logits, hit = model(w, mask)
                target = r.flatten(0, 1)[:, :-1][tradable]
                win = F.binary_cross_entropy_with_logits(hit[tradable], (target > 0).float())
                if mode == "ppo":
                    p = logits.softmax(-1)
                    ratio = p / old.clamp_min(1e-10)
                    surrogate = torch.minimum(ratio * adv, ratio.clamp(0.85, 1.15) * adv)
                    entropy = -(p * logits.log_softmax(-1)).sum(-1)
                    loss = -(old * surrogate).sum(-1).mean() - 0.002 * entropy.mean() + 0.08 * win
                else:
                    loss = F.smooth_l1_loss(logits[:, :-1][tradable], target, beta=0.5) + 0.2 * win
                opt.zero_grad()
                loss.backward()
                nn.utils.clip_grad_norm_(model.parameters(), 0.5)
                opt.step()
        if epoch in (2, 5, 10, 15, 20) or epoch == epochs:
            yield epoch, model
