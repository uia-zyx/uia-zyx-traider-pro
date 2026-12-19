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

    def market_context(self, obs):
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
        if not isinstance(self.temporal, HierarchicalMarketMemory):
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
        average = (assets * valid_now.unsqueeze(-1)).sum(1) / valid_now.sum(1, keepdim=True).clamp_min(1)
        value = self.value(torch.cat((pooled, average), dim=1))
        return assets, pooled, valid_now, weights, account, value

    def forward(self, obs):
        assets, pooled, valid_now, weights, _, value = self.market_context(obs)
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
        return mean, value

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

# Action contract: per asset BUY 25/50/100%, REDUCE 25/50/100%;
# final two actions are flatten and hold. One exact categorical likelihood,
# with masks applied identically to rollout and PPO update.
ACTION_SIZES = (0.25, 0.50, 1.0)
ACTIONS_PER_ASSET = 2 * len(ACTION_SIZES)


class WindowGRU(nn.Module):
    """Compress causal snapshots oldest→newest; skip absent observations."""

    def __init__(self, width):
        super().__init__()
        self.cell = nn.GRUCell(width, width)

    def forward(self, memory, src_key_padding_mask):
        hidden = torch.zeros_like(memory[:, 0])
        for i in range(memory.shape[1] - 1, -1, -1):
            updated = self.cell(memory[:, i], hidden)
            hidden = torch.where(src_key_padding_mask[:, i, None], hidden, updated)
        return hidden.unsqueeze(1)


class HierarchicalEncoder(TemporalMarketEncoder):
    """Shared asset ranking, regime experts, window memory and a conditional action head."""

    def __init__(self, n, feature_width, memory_tokens, width=64, risk=(1.0, 1.0, 999)):
        super().__init__(n, feature_width, memory_tokens, width)
        self.temporal = WindowGRU(width)
        self.latent_dim_pi = n * ACTIONS_PER_ASSET + 2
        self.risk = risk
        self.asset_choice = nn.Linear(width, 1)
        self.operation = nn.Linear(width, 2)
        self.size = nn.Linear(width, ACTIONS_PER_ASSET)
        self.global_action = nn.Linear(width, 4)
        # Group probabilities are independent of universe size.
        with torch.no_grad():
            self.global_action.bias.copy_(torch.tensor([0.0, 0.0, -1.0, 0.0]))

    def forward(self, obs):
        assets, pooled, valid, weights, account, value = self.market_context(obs)
        position_cap, gross_cap, max_positions = self.risk
        held = weights > 1e-6
        buy = valid & (account[:, :1] > 1e-6) & (weights < position_cap - 1e-6)
        buy = buy & (weights.sum(1, keepdim=True) < gross_cap - 1e-6)
        buy = buy & (held | (held.sum(1, keepdim=True) < max_positions))
        sell = valid & held
        allowed = torch.stack((buy, sell), -1).unsqueeze(-1).expand(-1, -1, -1, len(ACTION_SIZES))
        # P(operation) * P(asset,size | operation): the log probability is
        # exact for PPO. Masked logsumexp handles an empty buy/sell group.
        logits = self.asset_choice(assets).unsqueeze(-1) + self.operation(assets).unsqueeze(-1)
        logits = logits + self.size(assets).reshape(-1, self.n, 2, len(ACTION_SIZES))
        by_group = logits.masked_fill(~allowed, -1e9).transpose(1, 2).flatten(2)
        by_group = by_group - torch.logsumexp(by_group, dim=-1, keepdim=True)
        group_valid = torch.stack((buy.any(1), sell.any(1), sell.any(1), torch.ones_like(sell[:, 0])), dim=1)
        group = self.global_action(pooled).masked_fill(~group_valid, -1e9).log_softmax(1)
        joint = (by_group + group[:, :2, None]).reshape(-1, 2, self.n, len(ACTION_SIZES)).transpose(1, 2)
        joint = joint.masked_fill(~allowed, -1e9).flatten(1)
        return torch.cat((joint, group[:, 2:]), dim=1), value


class HierarchicalPortfolioPolicy(TemporalPortfolioPolicy):
    """Pure PPO: learns selection, entries, exits and sizing jointly."""

    def __init__(self, *args, risk=(1.0, 1.0, 999), **kwargs):
        self.risk = tuple(risk)
        super().__init__(*args, **kwargs)

    def _get_constructor_parameters(self):
        return {**super()._get_constructor_parameters(), "risk": self.risk}

    def _predict(self, observation, deterministic=False):
        if not deterministic:
            return super()._predict(observation, deterministic=False)
        # Greedy hierarchical decision, not argmax over a flat action list:
        # otherwise hold/cash would beat each individual buy by universe size.
        dist = self.get_distribution(observation).distribution
        return self.choice_from_probabilities(dist.probs)[0]

    def choice_from_probabilities(self, probabilities):
        n = (self.action_space.n - 2) // ACTIONS_PER_ASSET
        pairs = probabilities[:, :-2].reshape(-1, n, 2, len(ACTION_SIZES))
        groups = torch.cat((pairs.sum((1, 3)), probabilities[:, -2:]), 1)
        chosen = groups.argmax(1)
        indices = pairs.transpose(1, 2).flatten(2).argmax(2)
        buy = (indices[:, 0] // len(ACTION_SIZES)) * ACTIONS_PER_ASSET + indices[:, 0] % len(ACTION_SIZES)
        sell = (indices[:, 1] // len(ACTION_SIZES)) * ACTIONS_PER_ASSET + indices[:, 1] % len(ACTION_SIZES) + len(ACTION_SIZES)
        actions = torch.where(chosen == 0, buy, torch.where(chosen == 1, sell, n * ACTIONS_PER_ASSET + chosen - 2))
        return actions, groups

    def _build_mlp_extractor(self):
        n, invalid = divmod(self.action_space.n - 2, ACTIONS_PER_ASSET)
        if invalid or n < 1:
            raise ValueError("invalid hierarchical action space")
        width, rem = divmod(self.features_dim - 2, n)
        features, invalid = divmod(width - 3, self.memory_tokens)
        if rem or invalid or features < 2:
            raise ValueError("invalid hierarchical observation")
        self.mlp_extractor = HierarchicalEncoder(n, features - 1, self.memory_tokens, risk=self.risk)


class HierarchicalMarketMemory(nn.Module):
    """Fast per-symbol state and slow shared state, reset for each causal window."""

    def __init__(self, n, width):
        super().__init__()
        self.n = n
        self.fast = nn.GRUCell(width, width)
        self.slow = nn.GRUCell(width, width)
        self.feedback = nn.Linear(width, width, bias=False)
        self.norm = nn.LayerNorm(width)

    def forward(self, memory, src_key_padding_mask):
        fast = torch.zeros_like(memory[:, 0])
        slow = torch.zeros_like(fast[::self.n])
        seen = torch.zeros_like(src_key_padding_mask[:, 0])
        for i in reversed(range(memory.size(1))):
            valid = ~src_key_padding_mask[:, i]
            signal = self.feedback(slow).repeat_interleave(self.n, dim=0)
            fast = torch.where(valid[:, None], self.fast(memory[:, i] + signal, fast), fast)
            seen = seen | valid
            if i % 2 == 0:
                mask = seen.reshape(-1, self.n, 1)
                count = mask.sum(1)
                market = (fast.reshape(-1, self.n, fast.size(-1)) * mask).sum(1) / count.clamp_min(1)
                slow = torch.where(count > 0, self.slow(market, slow), slow)
                seen = torch.zeros_like(seen)
        return self.norm(fast + slow.repeat_interleave(self.n, dim=0)).unsqueeze(1)


class HRMPortfolioPolicy(HierarchicalPortfolioPolicy):
    """HRM-PPO Market Intelligence, with the original masked execution head."""

    def _build_mlp_extractor(self):
        super()._build_mlp_extractor()
        encoder = self.mlp_extractor
        encoder.temporal = HierarchicalMarketMemory(encoder.n, encoder.latent_dim_vf)
