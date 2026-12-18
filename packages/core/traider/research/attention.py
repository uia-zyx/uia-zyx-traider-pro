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


class TemporalMarketEncoder(nn.Module):
    """Causal snapshots, shared temporal attention and market-conditioned experts.

    The policy owns all decisions. Historical tokens include a validity bit.
    There are no externally predicted returns or ticker-specific parameters.
    """

    def __init__(self, n, feature_width, memory_tokens, width=48):
        super().__init__()
        self.n = n
        self.feature_width = feature_width
        self.memory_tokens = memory_tokens
        self.latent_dim_pi = n + 2
        self.latent_dim_vf = width
        self.feature_gate = nn.Sequential(nn.Linear(feature_width, feature_width), nn.Sigmoid())
        self.embed = nn.Sequential(nn.Linear(feature_width + 1, width), nn.LayerNorm(width), nn.SiLU())
        self.age = nn.Parameter(torch.zeros(1, memory_tokens, width))
        self.temporal = nn.TransformerEncoderLayer(
            width, 4, width * 2, dropout=0, batch_first=True, norm_first=True, activation="gelu"
        )
        self.account = nn.Linear(2, width)
        self.position = nn.Linear(2, width)
        self.market = nn.TransformerEncoderLayer(
            width, 4, width * 2, dropout=0, batch_first=True, norm_first=True, activation="gelu"
        )
        self.norm = nn.LayerNorm(width)
        self.experts = nn.ModuleList(
            nn.Sequential(nn.Linear(width, width), nn.SiLU(), nn.Linear(width, width)) for _ in range(4)
        )
        self.router = nn.Linear(width, len(self.experts))
        self.entry = nn.Linear(width, 1)
        self.exit = nn.Linear(width, 1)
        self.reserve = nn.Linear(width, 1)
        self.trade = nn.Linear(width, 1)
        self.value = nn.Sequential(nn.Linear(width * 2, width), nn.SiLU(), nn.LayerNorm(width))

    def forward(self, obs):
        n = self.n
        size = self.memory_tokens * (self.feature_width + 1)
        market, weights, age, tradable, account = torch.split(obs, [n * size, n, n, n, 2], dim=1)
        snapshots = market.reshape(-1, n, self.memory_tokens, self.feature_width + 1)
        valid = snapshots[..., -1] > 0
        data = snapshots[..., :-1].clamp(-8, 8)
        data = data.masked_fill(~valid.unsqueeze(-1), 0)
        data = data * self.feature_gate(data)
        memory = self.embed(torch.cat((data, valid.unsqueeze(-1).float()), -1))
        memory = memory.reshape(-1, self.memory_tokens, self.latent_dim_vf) + self.age
        padding = ~valid.reshape(-1, self.memory_tokens)
        # A fully absent asset still has a finite self token; cross attention
        # subsequently excludes it from both the ranking and the market state.
        padding = torch.cat((torch.zeros_like(padding[:, :1]), padding[:, 1:]), dim=1)
        encoded = self.temporal(memory, src_key_padding_mask=padding)[:, 0]
        assets = encoded.reshape(-1, n, self.latent_dim_vf) + self.position(
            torch.stack((weights, age), dim=-1)
        )
        valid_now = tradable > 0
        tokens = torch.cat((assets, self.account(account).unsqueeze(1)), dim=1)
        padding = torch.cat((~valid_now, torch.zeros_like(valid_now[:, :1])), dim=1)
        context = self.norm(self.market(tokens, src_key_padding_mask=padding))
        pooled = context[:, -1]
        mixture = self.router(pooled).softmax(-1)
        branches = torch.stack([expert(context[:, :n]) for expert in self.experts], dim=2)
        assets = context[:, :n] + (branches * mixture[:, None, :, None]).sum(2)
        score = self.entry(assets).squeeze(-1).masked_fill(~valid_now, -1e4)
        shares = (score * 3).softmax(1).masked_fill(~valid_now, 0)
        retain = self.exit(assets).squeeze(-1).sigmoid()
        current = weights.masked_fill(~valid_now, 0)
        held = current * retain
        reserve = self.reserve(pooled).sigmoid()
        budget = (1 - held.sum(1, keepdim=True)).clamp(0, 1) * (1 - reserve)
        target = held + budget * shares
        exposure = target.sum(1, keepdim=True).clamp(0, 1)
        mean = torch.cat(
            (target / exposure.clamp_min(1e-8), 1 - exposure, self.trade(pooled).sigmoid()), dim=1
        )
        average = (assets * valid_now.unsqueeze(-1)).sum(1) / valid_now.sum(1, keepdim=True).clamp_min(1)
        return mean, self.value(torch.cat((pooled, average), dim=1))

    def forward_actor(self, obs):
        return self(obs)[0]

    def forward_critic(self, obs):
        return self(obs)[1]


class TemporalPortfolioPolicy(PortfolioAttentionPolicy):
    def __init__(self, *args, memory_tokens=4, **kwargs):
        self.memory_tokens = int(memory_tokens)
        super().__init__(*args, **kwargs)

    def _build_mlp_extractor(self):
        n = self.action_space.shape[0] - 2
        width, rem = divmod(self.features_dim - 2, n)
        features, invalid = divmod(width - 3, self.memory_tokens)
        if rem or invalid or features < 2:
            raise ValueError("invalid temporal portfolio observation")
        self.mlp_extractor = TemporalMarketEncoder(n, features - 1, self.memory_tokens)

    def _get_constructor_parameters(self):
        return {**super()._get_constructor_parameters(), "memory_tokens": self.memory_tokens}


class CategoricalEncoder(TemporalMarketEncoder):
    def forward(self, obs):
        mean, value = super().forward(obs)
        # Give each action comparable logit scale on initialization. A
        # hierarchical probability product made cash/hold dominate argmax
        # against a stock by a factor of the number of instruments.
        trade = mean[:, -1:].clamp(1e-5, 1 - 1e-5)
        cash = mean[:, -2:-1].clamp(1e-5, 1 - 1e-5)
        shares = mean[:, :-2]
        stock_logits = (shares * self.n).clamp_min(1e-8).log() + torch.logit(trade) - torch.logit(cash)
        return torch.cat((stock_logits, torch.logit(cash), -torch.logit(trade)), 1), value


class CategoricalPortfolioPolicy(TemporalPortfolioPolicy):
    """Categorical likelihood for selecting one asset, cash, or hold."""

    def _build_mlp_extractor(self):
        n = self.action_space.n - 2
        width, rem = divmod(self.features_dim - 2, n)
        features, invalid = divmod(width - 3, self.memory_tokens)
        if rem or invalid or features < 2:
            raise ValueError("invalid categorical portfolio observation")
        self.mlp_extractor = CategoricalEncoder(n, features - 1, self.memory_tokens)
