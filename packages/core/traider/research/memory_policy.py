"""Standalone daily entry actor. No price predictor, teacher or pre-ranked shortlist."""

import torch
from torch import nn
from torch.distributions import Categorical


class WindowActor(nn.Module):
    def __init__(self, features=8, architecture="gru", width=24):
        super().__init__()
        self.architecture = architecture
        self.compress = nn.Sequential(nn.Conv1d(features, width, 4, stride=4), nn.GELU())
        self.memory = nn.GRU(width, width, batch_first=True)
        self.last = nn.Linear(features, width)
        self.query = nn.MultiheadAttention(width, 4, batch_first=True)
        self.cross = nn.TransformerEncoderLayer(width, 4, 2 * width, dropout=0.0, batch_first=True)
        self.cash = nn.Parameter(torch.zeros(1, 1, width))
        self.actor = nn.Linear(width, 3)
        self.reserve = nn.Linear(width, 1)
        self.value = nn.Linear(width, 1)

    def encode(self, x, valid):
        b, n, t, f = x.shape
        z = x.masked_fill(~valid[:, :, None, None], 0).reshape(b * n, t, f)
        h = self.last(z[:, -1:])
        if self.architecture == "gru":
            tokens = self.compress(z.transpose(1, 2)).transpose(1, 2)
            history, _ = self.memory(tokens)
            h = h + self.query(h, history, history, need_weights=False)[0] + history[:, -1:]
        tokens = torch.cat((h.reshape(b, n, -1), self.cash.expand(b, -1, -1)), 1)
        pad = torch.cat((~valid, torch.zeros_like(valid[:, :1])), 1)
        return self.cross(tokens, src_key_padding_mask=pad)

    def forward(self, x, valid):
        n = valid.shape[1]
        out = self.encode(x, valid)
        logits = self.actor(out[:, :n]).masked_fill(~valid[:, :, None], -1e9).flatten(1)
        return torch.cat((logits, self.reserve(out[:, -1])), 1), self.value(out[:, -1]).squeeze(1)


def fit(x, valid, rewards, validation_start, algorithm, architecture, seed, epochs=40):
    """One-step episodes. Select checkpoints on the validation tail only."""
    if algorithm not in ("PPO", "A2C", "ExpectedPG") or architecture not in ("last", "gru") or epochs < 5:
        raise ValueError("invalid experiment")
    torch.manual_seed(seed)
    model = WindowActor(x.shape[-1], architecture)
    opt = torch.optim.AdamW(model.parameters(), lr=0.001)
    best = None
    for epoch in range(epochs):
        xx = x[:validation_start]
        mask = valid[:validation_start]
        with torch.no_grad():
            logits, baseline = model(xx, mask)
            dist = Categorical(logits=logits)
            action = dist.sample()
            old = dist.log_prob(action)
            outcome = rewards[:validation_start].gather(1, action[:, None]).squeeze(1) * 100
            advantage = outcome - baseline
        for _ in range(3 if algorithm == "PPO" else 1):
            logits, critic = model(xx, mask)
            policy = Categorical(logits=logits)
            lp = policy.log_prob(action)
            ratio = (lp - old).exp()
            actor = (
                torch.minimum(ratio * advantage, ratio.clamp(0.85, 1.15) * advantage)
                if algorithm == "PPO"
                else lp * advantage
            )
            if algorithm == "ExpectedPG":
                # All actions have observable historical payoffs in this price-taker simulation.
                payoff = rewards[:validation_start] * 100
                actor = (policy.probs * (payoff - baseline[:, None])).sum(1)
            loss = (
                -actor.mean()
                + 0.25 * (critic - outcome).square().mean()
                - (0.012 if epoch < epochs // 2 else 0.002) * policy.entropy().mean()
            )
            opt.zero_grad()
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 0.5)
            opt.step()
        if (epoch + 1) % 5 == 0:
            with torch.no_grad():
                a = model(x[validation_start:], valid[validation_start:])[0].argmax(1)
                r = rewards[validation_start:].gather(1, a[:, None])
                score = float(torch.log1p(r).sum())
                if best is None or score > best[0]:
                    best = score, epoch + 1, {k: v.clone() for k, v in model.state_dict().items()}
    model.load_state_dict(best[2])
    return model.eval(), best[1]
