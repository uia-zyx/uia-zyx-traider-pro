"""Cross-sectional PPO with shared asset weights and an always-visible cash token."""

import torch
from stable_baselines3.common.policies import ActorCriticPolicy
from torch import nn


class MarketEncoder(nn.Module):
    def __init__(self, n, features, width=32):
        super().__init__()
        self.n = n
        self.features = features
        self.latent_dim_pi = n + 1
        self.latent_dim_vf = width
        self.asset = nn.Sequential(nn.Linear(features + 1, width), nn.LayerNorm(width), nn.SiLU())
        self.cash = nn.Linear(2, width)
        self.block = nn.TransformerEncoderLayer(
            width, 4, width * 2, dropout=0.0, activation="gelu", batch_first=True, norm_first=True
        )
        self.norm = nn.LayerNorm(width)
        self.rank = nn.Linear(width, 1)
        self.reserve = nn.Linear(width, 1)
        self.revision = nn.Linear(width, 1)

    def forward(self, obs):
        n = self.n
        values, weights, mask, account = torch.split(obs, [n * self.features, n, n, 2], dim=1)
        valid = mask > 0
        inputs = torch.cat([values.reshape(-1, n, self.features), weights.unsqueeze(-1)], -1)
        tokens = self.asset(inputs.masked_fill(~valid.unsqueeze(-1), 0))
        sequence = torch.cat([tokens, self.cash(account).unsqueeze(1)], dim=1)
        padding = torch.cat([~valid, torch.zeros_like(valid[:, :1])], dim=1)
        encoded = self.norm(self.block(sequence, src_key_padding_mask=padding))
        pooled = encoded[:, -1]
        scores = self.rank(encoded[:, :n]).squeeze(-1).masked_fill(~valid, -1e4)
        reserve = self.reserve(pooled)
        # Sparse relative scores. The environment projects ceilings and lots.
        shares = torch.softmax(scores * 3, dim=1).masked_fill(~valid, 0.0)
        gate = torch.where(valid.any(1, keepdim=True), reserve.sigmoid(), torch.ones_like(reserve))
        # Learn how much of the previous allocation to retain. Convert the
        # blended targets back into the environment's risky sleeve and cash.
        change = (self.revision(pooled) - 1.4).sigmoid()
        current = weights.masked_fill(~valid, 0.0)
        target = (1 - change) * current + change * shares * (1 - gate)
        exposure = target.sum(1, keepdim=True).clamp(0, 1)
        return torch.cat([target / exposure.clamp_min(1e-8), 1 - exposure], 1), pooled

    def forward_actor(self, obs):
        return self(obs)[0]

    def forward_critic(self, obs):
        return self(obs)[1]


class PortfolioAttentionPolicy(ActorCriticPolicy):
    """Keep the per-asset head equivariant under any ticker permutation."""

    def _build_mlp_extractor(self):
        n = self.action_space.shape[0] - 1
        width, rem = divmod(self.features_dim - 2, n)
        if rem or width < 3:
            raise ValueError("invalid portfolio observation")
        self.mlp_extractor = MarketEncoder(n, width - 2)

    def _build(self, lr_schedule):
        super()._build(lr_schedule)
        # A dense action head would assign learned preferences to ticker slots.
        self.action_net = nn.Identity()
        self.optimizer = self.optimizer_class(self.parameters(), lr=lr_schedule(1), **self.optimizer_kwargs)
