"""Portfolio RL environment and SB3 adapters (PPO, SAC, TD3).

The environment is a thin Gymnasium facade over
:class:`traider.research.execution.ExecutionState`, the same engine the trainer
uses for backtests. That is the whole point: a policy cannot be trained on
"weights × return" arithmetic and then be evaluated with lots, cash, fees and
partial fills, because those are no longer different code paths.

Contract:

* **observation** — per-asset features, current weights, tradability mask and
  the cash weight. Assets are in a fixed order recorded in the artifact.
* **action** — target weights for ``A`` assets plus a cash gate, each in
  ``[0, 1]``. The cash gate scales the risky sleeve; it is not an instrument.
* **post-processing** — the risk projection and lot rounding happen *after* the
  policy, in the environment, so no policy can bypass them.
* **timing** — the action chosen on bar ``t`` is executed on the next bar's
  quote (``latency_steps``), so a policy never trades the price it just saw.
* **reward** — ``log(NAV_next / NAV_now)`` where NAV already includes fees and
  slippage; costs are never subtracted twice.

Heavy libraries stay lazy: ``torch``/``stable_baselines3``/``gymnasium`` are
imported inside the adapter methods, and the module still imports cleanly when
the optional ``rl`` extra is missing.
"""

from __future__ import annotations

import hashlib
import json
import math
import tempfile
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from ..errors import ProviderUnavailableError, ValidationError
from . import backtest as BT
from .execution import CostModel, ExecutionState, OrderIntent, _money, _price
from .gbdt import dependency_report
from .registry import get_algorithm
from .trading_rules import TradingGate, TradingRules, session_of

RL_IMPL_VERSION = "12"

#: Weight of the drawdown increase in the reward (spec §3: log NAV change minus
#: ``0.25`` of the *increase* in drawdown). Without it a policy is free to earn
#: the same return through a much larger swing, and the comparison with a
#: buy-and-hold baseline stops meaning anything.
DRAWDOWN_PENALTY = 0.25

#: Multiplier on the *actual* round-trip cost when it enters the reward.
#:
#: Costs are already deducted from NAV, so they are inside ``log_return``. The
#: problem is salience: one round trip at 14 bps is 0.0014 of log return, and the
#: per-bar signal is ~0.0002, so the optimiser sees churn as almost free. This
#: term re-states the same cost at a slightly louder volume (2x) without
#: inventing a different number. A larger value was tried and made things worse:
#: at 0.05 of *notional* it outweighed the return signal 36x and the policy
#: stopped learning anything but "do not trade".
TURNOVER_COST_MULTIPLIER = 2.0

#: Adapters implemented here. Adding a name here without a branch in
#: :func:`_adapter_for` would advertise a model that cannot run, so the mapping
#: is the single source of truth for both.
SUPPORTED_RL = ("PPO", "SAC", "TD3")


def require_rl_dependencies(algorithm_id: str = "PPO") -> None:
    """Structured 503 when the RL stack is missing or the algorithm is unknown."""
    spec = get_algorithm(algorithm_id)
    if spec is None:
        raise ValidationError(
            f"неизвестный алгоритм {algorithm_id!r}",
            code="unknown_algorithm",
            field_errors=[{"field": "algorithm", "message": algorithm_id, "code": "unknown"}],
        )
    if spec.status != "available":
        raise ProviderUnavailableError(
            f"Алгоритм {algorithm_id} не реализован: {spec.reason}",
            code="algorithm_not_implemented",
            details={
                "algorithm": algorithm_id,
                "status": spec.status,
                "reason": spec.reason,
            },
        )
    report = dependency_report()
    missing = [module for module in spec.requires if not report.get(_module_key(module), False)]
    if missing:
        raise ProviderUnavailableError(
            f"Алгоритм {algorithm_id} недоступен: не установлены пакеты {', '.join(missing)}. "
            "Установите optional-extra: pip install 'traider-pro[rl]'",
            code="dependency_missing",
            details={
                "algorithm": algorithm_id,
                "missing": missing,
                "extra": "rl",
                "install": "pip install 'traider-pro[rl]'",
            },
        )


def _module_key(module: str) -> str:
    return module


def _gym_base() -> type:
    """``gymnasium.Env`` when installed, plain ``object`` otherwise."""
    try:  # noqa: PLC0415 - optional dependency by design
        import gymnasium  # noqa: PLC0415

        return gymnasium.Env  # type: ignore[return-value]
    except ImportError:
        return object


class _BaseEnv(_gym_base()):  # type: ignore[misc, valid-type]
    """Gymnasium base when available; keeps the module importable without it."""


def _box(low: Any, high: Any, shape: tuple[int, ...]) -> Any:
    """``gymnasium.spaces.Box`` when installed, a faithful stand-in otherwise."""
    try:  # noqa: PLC0415
        from gymnasium import spaces  # noqa: PLC0415

        dtype = np.float64 if np.isscalar(low) else np.float64
        return spaces.Box(
            low=np.full(shape, low, dtype=dtype),
            high=np.full(shape, high, dtype=dtype),
            shape=shape,
            dtype=dtype,
        )
    except ImportError:
        return _BoxSpace(low=low, high=high, shape=shape)


class _BoxSpace:
    """Minimal ``Box`` look-alike so the env works without Gymnasium installed."""

    def __init__(self, *, low: Any, high: Any, shape: tuple[int, ...]) -> None:
        self.shape = shape
        self.dtype = np.float64
        self.low = (
            np.full(shape, low, dtype=np.float64) if np.isscalar(low) else np.asarray(low)
        )
        self.high = (
            np.full(shape, high, dtype=np.float64) if np.isscalar(high) else np.asarray(high)
        )

    def sample(self) -> np.ndarray:
        spread = self.high - self.low
        return self.low + np.random.default_rng().random(self.shape) * spread

    def contains(self, value: Any) -> bool:
        array = np.asarray(value, dtype=np.float64)
        return bool(
            array.shape == self.shape
            and np.all(array >= self.low)
            and np.all(array <= self.high)
        )

    def __repr__(self) -> str:
        return f"Box(low={float(self.low.min())}, high={float(self.high.max())}, shape={self.shape})"


@dataclass(frozen=True, slots=True)
class EnvConfig:
    """Environment geometry: instruments, costs, risk limits, lots."""

    n_instruments: int
    lookback: int = 20
    commission_bps: float = 5.0
    slippage_bps: float = 2.0
    max_participation: float = 0.10
    max_position_weight: float = 0.20
    max_gross_exposure: float = 0.85
    max_positions: int = 10
    initial_cash: float = 1_000_000.0
    seed: int = 42
    latency_steps: int = 1
    feature_warmup: int = 0
    lots: tuple[int, ...] = ()
    active_research: bool = False
    instrument_ids: tuple[str, ...] = ()
    volatile: bool = False
    n_features: int = 1
    memory_lags: tuple[int, ...] = ()
    categorical: bool = False
    hierarchical: bool = False
    max_hold_bars: int = 0
    drawdown_objective: str = "incremental"
    portfolio_context: bool = False
    return_feature_index: int = -1
    stop_loss_pct: float = 0.0
    commission_sell_bps: float | None = None
    slippage_sell_bps: float | None = None
    fee_profile: dict[str, Any] | None = None

    @property
    def n_actions(self) -> int:
        """One weight per instrument plus the cash slot."""
        return self.n_instruments + 1 + bool(self.memory_lags)

    @property
    def observation_size(self) -> int:
        """Per-asset features + current weights + tradability mask + cash + clock.

        The last entry encodes elapsed bars without reading the session end.
        """
        per_asset = self.memory_width + 2 + bool(self.memory_lags)
        return self.n_instruments * per_asset + 2

    @property
    def memory_width(self) -> int:
        if not self.memory_lags:
            return max(1, self.n_features)
        return (self.n_features + 1 + (6 if self.portfolio_context else 0)) * (1 + len(self.memory_lags))

    @property
    def cost_model(self) -> CostModel:
        return CostModel(
            commission_bps=float(self.commission_bps),
            slippage_bps=float(self.slippage_bps),
            max_participation=float(self.max_participation),
            initial_cash=Decimal(str(self.initial_cash)),
            latency_steps=int(self.latency_steps),
            commission_sell_bps=self.commission_sell_bps,
            slippage_sell_bps=self.slippage_sell_bps,
            fee_profile=self.fee_profile,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_instruments": int(self.n_instruments),
            "lookback": int(self.lookback),
            "commission_bps": float(self.commission_bps),
            "commission_sell_bps": self.commission_sell_bps,
            "slippage_sell_bps": self.slippage_sell_bps,
            "slippage_bps": float(self.slippage_bps),
            "max_participation": float(self.max_participation),
            "max_position_weight": float(self.max_position_weight),
            "max_gross_exposure": float(self.max_gross_exposure),
            "max_positions": int(self.max_positions),
            "initial_cash": float(self.initial_cash),
            "seed": int(self.seed),
            "latency_steps": int(self.latency_steps),
            "lots": [int(item) for item in self.lots],
            "instrument_ids": list(self.instrument_ids),
            "n_features": int(self.n_features),
            "memory_lags": list(self.memory_lags),
            "categorical": self.categorical,
            "hierarchical": self.hierarchical,
            "max_hold_bars": self.max_hold_bars,
            "drawdown_objective": self.drawdown_objective,
            "portfolio_context": self.portfolio_context,
            "return_feature_index": self.return_feature_index,
            "stop_loss_pct": self.stop_loss_pct,
            "active_research": self.active_research,
            "observation_size": int(self.observation_size),
            "action_space": ({"type": "Discrete", "n": (6 if self.hierarchical else 1) * self.n_instruments + 2,
                              "target_shape": [self.n_actions]} if self.categorical else {
                "type": "Box",
                "low": 0.0,
                "high": 1.0,
                "shape": [self.n_actions],
                "cash_slot": True,
                "hold_gate": bool(self.memory_lags),
            }),
        }


class PortfolioEnv(_BaseEnv):  # type: ignore[misc, valid-type]
    """Long-only portfolio environment backed by the shared execution engine."""

    metadata = {"render_modes": []}

    def __init__(
        self,
        *,
        features: np.ndarray,
        prices: np.ndarray,
        available: np.ndarray,
        tradable: np.ndarray,
        costs: CostModel | None = None,
        config: EnvConfig | None = None,
        volumes: np.ndarray | None = None,
        opens: np.ndarray | None = None,
        lows: np.ndarray | None = None,
        start_step: int = 0,
        end_step: int | None = None,
        decision_mask: np.ndarray | None = None,
        rules: TradingRules | None = None,
        sessions: np.ndarray | None = None,
    ) -> None:
        if features.ndim == 2:
            features = features[:, :, None]
        if features.ndim != 3:
            raise ValueError("features must be (steps x instruments) or (steps x instruments x features)")
        n_steps, n_instruments, n_features = features.shape
        if prices.shape != (n_steps, n_instruments):
            raise ValueError("prices shape must match features")
        if available.shape != (n_steps, n_instruments):
            raise ValueError("available shape must match features")
        if tradable.shape != (n_steps, n_instruments):
            raise ValueError("tradable shape must match features")
        if volumes is not None and volumes.shape != (n_steps, n_instruments):
            raise ValueError("volumes shape must match features")
        self.features = np.asarray(features, dtype=np.float64)
        self.n_features = int(n_features)
        self.prices = np.asarray(prices, dtype=np.float64)
        if (opens is None) != (lows is None):
            raise ValueError("open and low arrays must be supplied together")
        self.opens = None if opens is None else np.asarray(opens, dtype=np.float64)
        self.lows = None if lows is None else np.asarray(lows, dtype=np.float64)
        if self.opens is not None and (self.opens.shape != self.prices.shape or self.lows.shape != self.prices.shape):
            raise ValueError("OHLC arrays must match prices")
        self.available = np.asarray(available, dtype=bool)
        self.tradable = np.asarray(tradable, dtype=bool)
        self.volumes = None if volumes is None else np.asarray(volumes, dtype=np.float64)
        self.costs = costs or BT.CostModel()
        self.config = config or EnvConfig(n_instruments=n_instruments)
        if self.config.n_instruments != n_instruments:
            raise ValueError("config.n_instruments must match the feature width")
        if self.config.n_features != self.n_features:
            # The declared schema must describe the data, otherwise a saved
            # policy would be loaded against a differently shaped observation.
            self.config = replace(self.config, n_features=self.n_features)
        self.start_step = max(0, int(start_step))
        self.history_start_step = self.start_step
        self.end_step = min(n_steps - 1, int(end_step) if end_step is not None else n_steps - 1)
        if self.end_step <= self.start_step:
            raise ValueError("environment window is too short")
        self.n_steps = n_steps
        self.n_instruments = n_instruments
        # Which steps the model is allowed to *decide* on. The benchmarks trade
        # only on decision steps; without this mask the policy traded on every
        # bar and paid commissions the baseline never paid, so RL could not win
        # (audit R1). ``None`` means "every step is a decision bar".
        if decision_mask is None:
            self.decision_mask = np.ones(n_steps, dtype=bool)
        else:
            mask = np.asarray(decision_mask, dtype=bool).reshape(-1)
            if mask.size != n_steps:
                raise ValueError("decision_mask must have one entry per step")
            self.decision_mask = mask
        self.rules = rules or TradingRules()
        self.gate = TradingGate(rules=self.rules)
        self.sessions = (
            np.zeros(n_steps, dtype=np.int64)
            if sessions is None
            else np.asarray(sessions, dtype=np.int64).reshape(-1)
        )
        if self.sessions.size != n_steps:
            raise ValueError("sessions must have one entry per step")
        # No inspection of the future length of the current session.
        indexes = np.arange(n_steps)
        starts = np.maximum.accumulate(np.where(np.r_[True, self.sessions[1:] != self.sessions[:-1]], indexes, 0))
        self._elapsed = indexes - starts
        self._rng = np.random.default_rng(self.config.seed)
        self._step = self.start_step
        self._state = self._fresh_state()
        self._nav_history: list[float] = []
        self._exposure_history: list[float | None] = []
        self._pending: list[tuple[int, np.ndarray]] = []
        self._opened: dict[str, int] = {}
        self._stop_due: set[str] = set()
        self._turnover = Decimal("0")
        self._step_turnover = Decimal("0")
        self._peak_nav = float(self._state.equity())
        self._drawdown_penalty = 0.0
        self._worst_drawdown = 0.0
        self._turnover_penalty = 0.0
        self._decisions_made = 0
        self._hold_decisions = 0
        self._entry_requests = 0
        self.action_space = _box(0.0, 1.0, (self.config.n_actions,))
        self.observation_space = _box(
            -np.inf, np.inf, (self.config.observation_size,)
        )

    # -- state ------------------------------------------------------------
    def _fresh_state(self) -> ExecutionState:
        lots = list(self.config.lots) or [1] * self.n_instruments
        if len(lots) != self.n_instruments:
            lots = [1] * self.n_instruments
        ids = list(self.config.instrument_ids) or [
            f"asset_{index}" for index in range(self.n_instruments)
        ]
        state = ExecutionState(
            instrument_ids=ids,
            lots=lots,
            costs=self.config.cost_model,
            cash=_money(Decimal(str(self.config.initial_cash))),
        )
        return state

    def _instrument_ids(self) -> list[str]:
        return list(self._state.instrument_ids)

    def _current_weights(self) -> np.ndarray:
        equity = float(self._state.equity())
        weights = np.zeros(self.n_instruments, dtype=np.float64)
        if equity <= 0:
            return weights
        for index, instrument in enumerate(self._instrument_ids()):
            quantity = float(self._state.positions.get(instrument, 0))
            price = self._state.last_price(instrument)
            if quantity > 0 and price is not None:
                weights[index] = float(price) * quantity / equity
        return weights

    def _mark(self, step: int, prices=None) -> dict[str, Decimal]:
        marks: dict[str, Decimal] = {}
        for index, instrument in enumerate(self._instrument_ids()):
            value = (self.prices if prices is None else prices)[step, index]
            if self.available[step, index] and np.isfinite(value) and value > 0:
                marks[instrument] = _price(float(value))
        self._state.mark(marks)
        return marks

    def _cash_weight(self) -> float:
        equity = float(self._state.equity())
        if equity <= 0:
            return 0.0
        return max(0.0, min(1.0, float(self._state.cash) / equity))

    def _session_progress(self, step: int) -> float:
        """Bounded elapsed bars, independent of future data availability."""
        elapsed = float(self._elapsed[step])
        return elapsed / (elapsed + 16.0)

    def decision_due(self) -> bool:
        """Read the schedule without advancing the trading gate."""
        b = self
        t = b._step
        return bool(b.decision_mask[t] and (
            b.sessions[t] != b.gate.session_id or
            t - b.gate.last_decision_step >= max(1, b.rules.rebalance_bars)))

    def _context_token(self, data, valid, *, current=False):
        if not self.config.portfolio_context:
            return np.column_stack((data, valid))
        mask = np.asarray(valid, dtype=bool)
        context = np.zeros((self.n_instruments, 6), dtype=np.float64)
        index = self.config.return_feature_index
        if 0 <= index < data.shape[1] and mask.any():
            r = data[:, index]
            context[mask, 0] = r[mask].mean()
            context[mask, 1] = r[mask].std()
            context[mask, 2] = r[mask] - r[mask].mean()
        if current:
            for i, name in enumerate(self._instrument_ids()):
                basis = self._state.average_cost.get(name)
                mark = self._state.last_price(name)
                if mask[i] and basis and mark and self._state.positions.get(name, 0) > 0:
                    context[i, 3] = np.clip(100 * (float(mark / basis) - 1), -8, 8)
            context[mask, 4] = 100 * float(self._state.costs.round_trip_cost)
            nav = float(self._state.equity())
            context[mask, 5] = np.clip(100 * (nav / max(self._peak_nav, 1e-12) - 1), -8, 0)
        return np.column_stack((data, context, valid))

    def _observation(self) -> np.ndarray:
        step = min(self._step, self.n_steps - 1)
        tradable = (self.tradable[step] & self.available[step]).astype(np.float64)
        available = self.available[step].astype(np.float64)
        # ``features`` is (steps x instruments x features): the mask applies per
        # asset, so an untradable row cannot leak its features into the policy.
        block = self.features[step] * available[:, None]
        block = np.where(tradable[:, None] > 0, block, 0.0)
        if self.config.memory_lags:
            tokens = [self._context_token(block, tradable, current=True)]
            for lag in self.config.memory_lags:
                past = step - lag
                valid = (self.available[past] & self.tradable[past]) if past >= (self.history_start_step if self.config.portfolio_context else self.start_step) else np.zeros_like(tradable, dtype=bool)
                values = np.where(valid[:, None], self.features[max(0, past)], 0.0)
                tokens.append(self._context_token(values, valid.astype(float)))
            block = np.concatenate(tokens, axis=1)
        observation = np.concatenate(
            [
                block.reshape(-1),
                self._current_weights(),
                *([np.array([
                    min(1.0, (step - self._opened[name]) / max(1, self.config.max_hold_bars or 20))
                    if name in self._opened else 0.0 for name in self._instrument_ids()
                ])] if self.config.memory_lags else []),
                tradable,
                np.array([self._cash_weight()], dtype=np.float64),
                np.array([self._session_progress(step)], dtype=np.float64),
            ]
        )
        return np.nan_to_num(observation, nan=0.0, posinf=0.0, neginf=0.0)

    # -- action -----------------------------------------------------------
    def action_to_targets(self, action: np.ndarray) -> np.ndarray:
        """Policy output → risk-projected, tradable-only target weights."""
        raw = np.asarray(action, dtype=np.float64).reshape(-1)
        if raw.size != self.config.n_actions:
            raise ValueError(f"action must have {self.config.n_actions} entries")
        raw = np.clip(np.nan_to_num(raw, nan=0.0), 0.0, 1.0)
        # Temporal policies learn an explicit no-op, preserving units rather
        # than recomputing a slightly different target on every candle.
        if self.config.memory_lags and raw[-1] <= 0.05:
            return self._current_weights()
        instrumental = raw[: self.n_instruments]
        cash_gate = float(raw[self.n_instruments])
        sleeve = instrumental * max(0.0, 1.0 - cash_gate)
        step = min(self._step, self.n_steps - 1)
        eligible = self.tradable[step] & self.available[step]
        if self.config.memory_lags and not self.config.categorical:
            # Continuous revision instead of a binary gate at 0.5: PPO can
            # learn small adjustments without having to cross a discontinuity.
            current = self._current_weights()
            revision = float((raw[-1] - 0.05) / 0.95)
            sleeve = current + revision * (sleeve - current)
            # Ignore dust-sized target changes; no reward for activity itself.
            sleeve = np.where(abs(sleeve - current) < 0.005, current, sleeve)
        sleeve = np.where(eligible, sleeve, 0.0)
        projected = BT.project_risk(
            sleeve.reshape(1, -1),
            max_position_weight=self.config.max_position_weight,
            max_gross_exposure=self.config.max_gross_exposure,
            max_positions=self.config.max_positions,
        )
        return projected.reshape(-1)

    # -- gym API ----------------------------------------------------------
    def reset(self, *, seed: int | None = None, options: dict[str, Any] | None = None):
        if seed is not None:
            self._rng = np.random.default_rng(seed)
        _ = options
        self._step = self.start_step
        self._state = self._fresh_state()
        self._nav_history = []
        self._exposure_history = []
        self._pending = []
        self._opened = {}
        self._stop_due = set()
        self._turnover = Decimal("0")
        self._step_turnover = Decimal("0")
        self._drawdown_penalty = 0.0
        self._worst_drawdown = 0.0
        self._turnover_penalty = 0.0
        self._decisions_made = 0
        self._hold_decisions = 0
        self._entry_requests = 0
        self.gate.reset()
        self._mark(self._step)
        self._peak_nav = float(self._state.equity())
        return self._observation(), {}

    def step(self, action: np.ndarray):
        if self._step >= self.end_step:
            raise RuntimeError("episode finished; call reset()")
        decision_step = self._step
        next_step = decision_step + 1
        nav_before = float(self._state.equity())
        session = int(self.sessions[decision_step])

        # A decision is only *produced* on a bar the fold declared a decision
        # bar, and only when the revisit schedule allows it. On every other bar
        # the environment holds the previous target: it neither rebalances nor
        # charges a commission (audit R1, R8).
        if self.decision_mask[decision_step] and self.gate.due(decision_step, session):
            desired = self.action_to_targets(action)
            held = self._current_weights()
            if np.allclose(desired, held, atol=1e-12, rtol=0):
                self._hold_decisions += 1
            if np.any(desired > held + 1e-12):
                self._entry_requests += 1
            admitted = self.gate.filter(
                step=decision_step,
                targets={
                    name: float(desired[index])
                    for index, name in enumerate(self._instrument_ids())
                },
                held={
                    name: float(held[index])
                    for index, name in enumerate(self._instrument_ids())
                },
                instrument_order=self._instrument_ids(),
            )
            targets = np.asarray(
                [admitted.get(name, 0.0) for name in self._instrument_ids()],
                dtype=np.float64,
            )
            self._decisions_made += 1
            latency = max(1, int(self.config.latency_steps))
            # A banded position means keep units, not retarget after the next quote.
            targets[np.abs(targets - held) <= 1e-12] = np.nan
            self._pending.append((decision_step + latency, targets))
        else:
            if self.decision_mask[decision_step]:
                self.gate.decisions_skipped_rebalance += 1

        # A holding deadline is evaluated using actual fills and the current
        # clock. It cannot depend on the next bar's price. An unfilled exit
        # remains due; queued increases are cancelled for the overdue asset.
        expired = []
        if self.config.max_hold_bars > 0 or self.config.stop_loss_pct > 0:
            due = decision_step + max(1,self.config.latency_steps)
            for i, name in enumerate(self._instrument_ids()):
                if name not in self._opened:
                    continue
                basis = self._state.average_cost.get(name)
                mark = self._state.last_price(name)
                if (self.config.stop_loss_pct > 0 and basis and mark and
                        self.available[decision_step, i] and self.tradable[decision_step, i] and
                        float(mark / basis) - 1 <= -self.config.stop_loss_pct):
                    self._stop_due.add(name)
                if (name in self._stop_due or (self.config.max_hold_bars > 0 and
                        due-self._opened[name]>=self.config.max_hold_bars)):
                    expired.append(i)
            if expired:
                for _, queued in self._pending:
                    # Keep an already scheduled reduction at its earlier time.
                    for index in expired:
                        if queued[index] != 0:
                            queued[index] = np.nan
                targets = np.full(self.n_instruments,np.nan)
                for index in expired:
                    if not any(row[index] == 0 for _,row in self._pending):
                        targets[index]=0.0
                if np.isfinite(targets).any():
                    self._pending.append((due,targets))
        quotes = self._mark(next_step, self.opens)
        self._execute_due(next_step, quotes)
        if self.opens is not None:
            self._intrabar_stops(next_step)
            self._mark(next_step)

        nav_after = float(self._state.equity())
        log_return = math.log(nav_after / nav_before) if nav_before > 0 and nav_after > 0 else 0.0
        previous_peak = self._peak_nav
        self._peak_nav = max(self._peak_nav, nav_after)
        drawdown = 0.0 if self._peak_nav <= 0 else (nav_after - self._peak_nav) / self._peak_nav
        previous_drawdown = (
            0.0 if previous_peak <= 0 else (nav_before - previous_peak) / previous_peak
        )
        # Drawdown is a non-negative fraction; only an *increase* is penalised,
        # so recovering from a trough is never punished (spec §3).
        penalty = DRAWDOWN_PENALTY * max(0.0, (-drawdown) - (-previous_drawdown))
        if self.config.drawdown_objective == "maximum":
            # Penalize a new worst drawdown once; repeated oscillations
            # inside the same trough do not accumulate extra punishment.
            penalty = DRAWDOWN_PENALTY * max(0.0, -drawdown - self._worst_drawdown)
            self._worst_drawdown = max(self._worst_drawdown, -drawdown)
        self._drawdown_penalty += penalty
        # Turnover is charged at the reward scale, not only in the ledger. A 14 bps
        # round trip is 0.0014 of log return while one bar's signal is ~0.0002, so
        # an agent optimising net NAV alone learns to churn: the run that
        # motivated this turned over 238x equity and paid 83k in fees on 1M
        # capital. The ledger is unchanged; the reward restates the *same* cost
        # with a small multiplier so the optimiser can see it.
        step_turnover = float(self._step_turnover) / max(1.0, float(self.config.initial_cash))
        round_trip = float(self._state.costs.round_trip_cost)
        turnover_penalty = 0.0 if self.config.active_research else TURNOVER_COST_MULTIPLIER * step_turnover * round_trip
        self._turnover_penalty += turnover_penalty
        reward = log_return - penalty - turnover_penalty
        self._step_turnover = Decimal("0")
        self._nav_history.append(nav_after)
        # Exposure is measured, not assumed: the report's «средняя доля в рынке»
        # was always «—» for RL because the episode recorded only NAV.
        position_value = float(self._state.position_value())
        self._exposure_history.append(
            round(position_value / nav_after, 6) if nav_after > 0 else None
        )
        self._step = next_step
        terminated = self._step >= self.end_step
        info = {
            "nav": round(nav_after, 2),
            "net_return": round(log_return, 8),
            "reward": round(float(reward), 8),
            "reward_drawdown_penalty": round(float(penalty), 8),
            "cash": format(_money(self._state.cash), "f"),
            "positions": sum(
                1 for quantity in self._state.positions.values() if quantity > 0
            ),
            "drawdown": round(drawdown, 6),
            "turnover": round(
                float(self._turnover) / max(1.0, float(self.config.initial_cash)), 6
            ),
            "fills": len(self._state.fill_log),
            "pending_orders": len(self._pending),
            "holding_deadline_exits": expired,
            "decisions": self._decisions_made,
            "step": self._step,
        }
        return self._observation(), float(reward), terminated, False, info

    def _intrabar_stops(self, step):
        # Ex-post execution simulation only. The policy never receives the
        # next candle's low. A gap through the stop fills at the worse open.
        if self.config.stop_loss_pct <= 0:
            return
        for i, name in enumerate(self._instrument_ids()):
            qty = self._state.positions.get(name, 0)
            basis = self._state.average_cost.get(name)
            opening, low = self.opens[step, i], self.lows[step, i]
            if (not qty or not basis or not self.available[step, i] or not self.tradable[step, i]
                    or not np.isfinite([opening, low]).all() or low <= 0 or opening <= 0):
                continue
            stop = float(basis) * (1 - self.config.stop_loss_pct)
            if low > stop:
                continue
            volume = None
            if self.volumes is not None:
                # Reserve the participation consumed by fills at the open.
                # Volume is an ex-post candle capacity proxy, not a quote.
                used = 0
                for f in reversed(self._state.fill_log):
                    if f.executed_at != step:
                        break
                    if f.instrument_id == name:
                        used += f.quantity
                cap = max(0.0, float(self.config.max_participation))
                volume = max(0.0, float(self.volumes[step, i]) - used / max(cap, 1e-12))
            price = _price(min(opening, stop))
            fill = self._state.execute(OrderIntent(name, -qty, reason="stop_loss"),
                                       step=step, price=price, volume=volume)
            if fill:
                self._turnover += fill.notional
                self._step_turnover += fill.notional
            if self._state.positions.get(name, 0) <= 0:
                self._opened.pop(name, None)
                self._stop_due.discard(name)
            else:
                self._stop_due.add(name)

    def _execute_due(
        self, step: int, quotes: dict[str, Decimal]
    ) -> None:
        """Fill matured decisions at this step's quotes, keeping turnover exact.

        Turnover is accumulated from the fills themselves instead of re-summing
        the whole log on every step, so a long episode stays linear.
        """
        due = [item for item in self._pending if item[0] <= step]
        if not due:
            return
        self._pending = [item for item in self._pending if item[0] > step]
        instrument_ids = self._instrument_ids()
        for _scheduled, targets in due:
            price_map: dict[str, Decimal | None] = {
                instrument: quotes.get(instrument) if self.tradable[step, index] else None
                for index, instrument in enumerate(instrument_ids)
            }
            target_map = {
                instrument: float(targets[index]) if np.isfinite(targets[index]) else 0.0
                for index, instrument in enumerate(instrument_ids)
            }
            for intent in self._state.plan(targets=target_map, prices=price_map):
                index = instrument_ids.index(intent.instrument_id)
                if not np.isfinite(targets[instrument_ids.index(intent.instrument_id)]):
                    continue
                volume = None
                if self.volumes is not None:
                    raw_volume = self.volumes[step, index]
                    volume = float(raw_volume) if np.isfinite(raw_volume) and raw_volume > 0 else 0.0
                before = self._state.positions.get(intent.instrument_id,0)
                fill = self._state.execute(
                    intent,
                    step=step,
                    price=price_map.get(intent.instrument_id),
                    volume=volume,
                )
                if fill is not None:
                    after = self._state.positions.get(intent.instrument_id,0)
                    if before <= 0 and after > 0:
                        self._opened[intent.instrument_id] = step
                    elif after <= 0:
                        self._opened.pop(intent.instrument_id,None)
                        self._stop_due.discard(intent.instrument_id)
                    self._turnover += fill.notional
                    self._step_turnover += fill.notional

    # -- reporting --------------------------------------------------------
    def metrics(self) -> dict[str, Any]:
        """Metrics comparable to the baselines (same engine, same costs)."""
        initial = float(self.config.initial_cash)
        navs = [initial] + [float(entry) for entry in self._nav_history]
        equity = [float(value) for value in navs]
        final = equity[-1]
        pnl = final - initial
        turnover = float(self._turnover) / initial if initial else 0.0
        commission = sum(
            (fill.commission for fill in self._state.fill_log), Decimal("0")
        )
        slippage = sum(
            (fill.slippage for fill in self._state.fill_log), Decimal("0")
        )
        return {
            "initial_cash": format(_money(Decimal(str(initial))), "f"),
            "final_equity": format(_money(Decimal(str(round(final, 2)))), "f"),
            "net_pnl": format(_money(Decimal(str(round(pnl, 2)))), "f"),
            "net_pnl_pct": round(pnl / initial if initial else 0.0, 6),
            "gross_pnl_before_costs": format(_money(Decimal(str(pnl)) + commission + slippage), "f"),
            "mean_exposure": (round(float(np.mean([v for v in self._exposure_history if v is not None])), 6)
                              if any(v is not None for v in self._exposure_history) else None),
            "max_drawdown": round(BT.max_drawdown(equity), 6),
            "turnover": round(turnover, 6),
            "trade_count": len(self._state.fill_log),
            "steps": len(self._nav_history),
            # Commission and slippage are reported apart: their sum was called
            # "commission" in the audit, which overstated the broker fee by the
            # modelled impact (audit R10).
            "fees_paid": format(_money(self._state.fees_paid), "f"),
            "commission_paid": format(_money(commission), "f"),
            "slippage_paid": format(_money(slippage), "f"),
            "realized_pnl": format(_money(self._state.realized_pnl), "f"),
            "partial_fills": sum(
                1 for item in self._state.skipped if item.get("reason") == "partial_fill"
            ),
            "skipped_count": len(self._state.skipped),
            "decisions": int(self._decisions_made),
            "hold_decisions": int(self._hold_decisions),
            "entry_requests": int(self._entry_requests),
            "activity_status": (
                "active" if self._state.fill_log else
                "no_entry" if not self._entry_requests else "no_execution"
            ),
            "drawdown_penalty": round(float(self._drawdown_penalty), 8),
            "turnover_penalty": round(float(self._turnover_penalty), 8),
            "trading_rules": self.gate.to_dict(),
        }

    def history(self) -> list[dict[str, Any]]:
        return [fill.to_dict() for fill in self._state.fill_log]

    def nav_history(self) -> list[float]:
        """The NAV series this episode produced, oldest first."""
        return list(self._nav_history)

    def equity_curve(self) -> list[dict[str, Any]]:
        """The curve the report consumes, including measured exposure."""
        return [
            {
                "step": index,
                "equity": float(value),
                "exposure": (
                    self._exposure_history[index]
                    if index < len(self._exposure_history)
                    else None
                ),
            }
            for index, value in enumerate(self._nav_history)
        ]

    def skipped_events(self) -> list[dict[str, Any]]:
        """Intents that produced no fill, with their reason code."""
        return [dict(item) for item in self._state.skipped]


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------


#: Keys that describe the *job*, not the SB3 constructor. Passing them to
#: ``PPO(...)`` raises ``TypeError``, and silently ignoring them would hide a
#: typo in the model parameters.
NON_HYPERPARAMS = frozenset(
    {"total_timesteps", "seeds", "seed", "params", "dataset", "algorithm", "preset", "architecture"}
)


def _hyperparameters(params: dict[str, Any] | None) -> dict[str, Any]:
    """Job-level parameters removed, so only constructor kwargs remain."""
    return {
        key: value
        for key, value in (params or {}).items()
        if key not in NON_HYPERPARAMS
    }


def categorical_action(action, n: int) -> np.ndarray:
    """Map an explicit stock / cash / hold decision to execution targets."""
    selected = int(np.asarray(action).item())
    if not 0 <= selected < n + 2:
        raise ValueError("invalid categorical action")
    output = np.zeros(n + 2)
    if selected == n + 1:
        return output
    output[-1] = 1
    output[selected] = 1
    return output


def hierarchical_action(action, observation, n: int, risk=(1.0, 1.0, 999)) -> np.ndarray:
    """Preserve unrelated positions; operate on only the selected security."""
    selected = int(np.asarray(action).item())
    if not 0 <= selected < 6 * n + 2:
        raise ValueError("invalid hierarchical action")
    output = np.zeros(n + 2)
    if selected == 6 * n + 1:
        return output
    obs = np.asarray(observation).reshape(-1)
    weights = obs[-3*n-2:-2*n-2].copy()
    tradable = obs[-n-2:-2] > 0
    cash = max(0.0, float(obs[-2]))
    position_cap, gross_cap, max_positions = risk
    if selected == 6 * n:
        output[:n] = np.where(tradable, 0.0, weights)
    else:
        asset, operation = divmod(selected, 6)
        if not tradable[asset]:
            return output
        fraction = (0.25, 0.50, 1.0)[operation % 3]
        output[:n] = weights
        if operation < 3:
            remaining = max(0.0, min(cash, gross_cap - weights.sum(), position_cap - weights[asset]))
            if weights[asset] <= 1e-6 and np.count_nonzero(weights > 1e-6) >= max_positions:
                remaining = 0.0
            output[asset] += remaining * fraction
        else:
            output[asset] *= 1.0 - fraction
    output[-1] = 1.0
    return output


def policy_action(model, observation, n: int, deterministic=True):
    action, _ = model.predict(observation, deterministic=deterministic)
    if getattr(model.action_space, "n", None) is not None:
        if model.action_space.n == 6 * n + 2:
            return hierarchical_action(action, observation, n, getattr(model.policy, "risk", (1.0, 1.0, 999)))
        return categorical_action(action, n)
    return np.asarray(action, dtype=np.float64)


class DecisionEnv(_BaseEnv):
    """One learning transition per actionable decision. Still mark every bar."""
    def __init__(self, base: PortfolioEnv):
        self.base = base
        self.observation_space = base.observation_space
        self.action_space = base.action_space
        if base.config.categorical:
            from gymnasium import spaces
            self.action_space = spaces.Discrete((6 if base.config.hierarchical else 1) * base.n_instruments + 2)

    def _due(self) -> bool:
        return self.base.decision_due()

    def reset(self, *, seed=None, options=None):
        observation, info = self.base.reset(seed=seed, options=options)
        while not self._due():
            observation, _, done, truncated, info = self.base.step(np.zeros(self.base.action_space.shape))
            if done or truncated:
                raise ValueError("no actionable decisions in training window")
        return observation, info

    def step(self, action):
        if self.base.config.categorical:
            action = (hierarchical_action(action, self.base._observation(), self.base.n_instruments,
                                          (self.base.config.max_position_weight, self.base.config.max_gross_exposure, self.base.config.max_positions))
                      if self.base.config.hierarchical else categorical_action(action, self.base.n_instruments))
        total = 0.0
        count = 0
        while True:
            observation, reward, done, truncated, info = self.base.step(action)
            total += reward
            count += 1
            if done or truncated or self._due():
                # Optimizer units only. The ledger, metrics and raw rewards stay unscaled.
                return observation, 100.0 * total, done, truncated, dict(info, bars=count, raw_reward=total)


@dataclass(slots=True)
class PolicyAdapter:
    """One SB3 algorithm behind a single, saveable interface."""

    algorithm_id: str
    params: dict[str, Any] = field(default_factory=dict)
    model: Any = None
    config: EnvConfig | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)

    # -- training ---------------------------------------------------------
    def fit(
        self,
        env: PortfolioEnv,
        *,
        total_timesteps: int = 2000,
        seed: int = 42,
        eval_env: PortfolioEnv | None = None,
        eval_freq: int | None = None,
        patience: int = 4,
        **kwargs: Any,
    ) -> PolicyAdapter:
        require_rl_dependencies(self.algorithm_id)
        algorithm, defaults = _sb3_algorithm(self.algorithm_id)
        from stable_baselines3.common.vec_env import DummyVecEnv  # noqa: PLC0415

        callback = None
        if eval_env is not None:
            # Real early stopping: keep the best weights on the *validation*
            # window and restore them, stopping after ``patience`` checks with no
            # improvement. The previous callback passed
            # ``best_model_save_path=None`` and no patience, so the run always
            # trained to the end and saved the last (not the best) policy while
            # the report claimed early stopping (audit R5).
            #
            # ``eval_freq`` used to default to 8192 while a preset budget was
            # 4096: the callback was never called, so validation was never
            # measured and ``best_checkpoint_restored`` was always False. A
            # frequency that fits the budget several times over makes the
            # evaluation real instead of decorative.
            if eval_freq is None:
                eval_freq = _default_eval_freq(total_timesteps)
            callback = _make_eval_callback(
                self.algorithm_id,
                eval_env,
                seed,
                eval_freq=eval_freq,
                patience=patience,
            )
        vec = DummyVecEnv([lambda: DecisionEnv(env)])  # type: ignore[list-item]
        merged = dict(defaults)
        merged.update(_hyperparameters(self.params))
        merged.update(_hyperparameters(kwargs))
        merged.setdefault("verbose", 0)
        requested_device = str(merged.get("device", "auto"))
        merged["device"] = resolve_training_device(requested_device)
        from . import audit
        audit.message(f"Устройство обучения · {'GPU (CUDA)' if merged['device'] == 'cuda' else 'CPU'}"
                      + (" · GPU недоступен, выбран CPU" if requested_device == "auto" and merged["device"] == "cpu" else ""))
        merged["seed"] = int(seed)
        if self.algorithm_id == "TD3" and "action_noise" not in merged:
            from stable_baselines3.common.noise import NormalActionNoise
            merged["action_noise"] = NormalActionNoise(np.zeros(env.config.n_actions),
                                                       np.full(env.config.n_actions, 0.1))
        policy = "MlpPolicy"
        if self.algorithm_id == "PPO" and env.config.active_research:
            from .attention import CategoricalPortfolioPolicy, HierarchicalPortfolioPolicy, PortfolioAttentionPolicy, TemporalPortfolioPolicy
            if env.config.memory_lags:
                policy = (HierarchicalPortfolioPolicy if env.config.hierarchical else
                          CategoricalPortfolioPolicy if env.config.categorical else TemporalPortfolioPolicy)
                merged["policy_kwargs"] = {
                    "ortho_init": False, "log_std_init": -2.1,
                    "memory_tokens": 1 + len(env.config.memory_lags),
                }
                if env.config.categorical:
                    merged["policy_kwargs"].pop("log_std_init",None)
                if env.config.hierarchical:
                    if self.params.get("architecture") in ("hrm", "hrm_context"):
                        from .attention import HRMPortfolioPolicy
                        policy = HRMPortfolioPolicy
                    merged["policy_kwargs"]["risk"] = (env.config.max_position_weight, env.config.max_gross_exposure, env.config.max_positions)
            else:
                policy = PortfolioAttentionPolicy
                merged["policy_kwargs"] = {"ortho_init": False, "log_std_init": -2.1}
        self.model = algorithm(policy, vec, **merged)
        self.diagnostics["architecture"] = self.model.policy.__class__.__name__
        self.model.set_random_seed(int(seed))
        if self.algorithm_id=="PPO" and env.config.active_research and total_timesteps>=2*self.model.n_steps:
            from .curriculum import train
            self.diagnostics["curriculum"]=train(self.model,env,int(total_timesteps),int(seed),callback)
        else:
            self.model.learn(total_timesteps=int(total_timesteps), progress_bar=False, callback=callback)
        trained_steps = int(self.model.num_timesteps)
        self.config = env.config
        best_restored = False
        if callback is not None:
            best = getattr(callback, "_traider_best", None)
            if best is not None:
                self.model = best
                best_restored = True
        self.diagnostics.update(
            {
                "algorithm": self.algorithm_id,
                "device": str(self.model.device),
                "requested_device": requested_device,
                "total_timesteps": int(total_timesteps),
                "actual_decision_steps": trained_steps,
                "reward_multiplier": 100.0,
                "seed": int(seed),
                "observation_size": env.config.observation_size,
                "n_actions": env.config.n_actions,
                "policy": self.model.policy.__class__.__name__,
                "post_processing": ["lot_rounding", "risk_projection"],
                "vector_env": "DummyVecEnv(n_envs=1)",
                # Reported only when it really happened: a claim the code does
                # not implement is worse than no claim at all.
                "early_stopping": bool(eval_env is not None),
                "active_checkpoint_found": getattr(callback, "_seen_active", None),
                "selected_checkpoint_active": getattr(callback, "_best_active", None),
                "eval_freq": int(eval_freq) if eval_env is not None else None,
                "patience": int(patience) if eval_env is not None else None,
                "best_checkpoint_restored": best_restored,
                "best_validation_score": (
                    getattr(callback, "_traider_best_score", None)
                    if callback is not None
                    else None
                ),
                "evaluations": (
                    int(getattr(callback, "_traider_evaluations", 0))
                    if callback is not None
                    else 0
                ),
                "params": {key: value for key, value in merged.items() if key != "callback"},
                # One row per validation pass: timestep, net return, drawdown,
                # turnover, trades and whether it improved. This is the training
                # log, kept on the artifact so a red run can be explained after
                # the fact instead of guessed at.
                "training_log": list(getattr(callback, "traider_log", []) or []),
            }
        )
        return self

    # -- inference --------------------------------------------------------
    def predict(self, observation: np.ndarray, *, deterministic: bool = True) -> np.ndarray:
        if self.model is None:
            raise ValidationError(
                f"{self.algorithm_id} не обучен", code="model_not_fitted"
            )
        return policy_action(self.model, observation, self.config.n_instruments, deterministic)

    # -- artifacts --------------------------------------------------------
    def save(self, path: Path) -> dict[str, Any]:
        """Write the *loadable* SB3 archive and return its manifest facts."""
        if self.model is None:
            raise ValidationError(
                f"{self.algorithm_id} не обучен: сохранять нечего", code="model_not_fitted"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        target = path.with_suffix(".zip")
        self.model.save(str(target))
        payload = target.read_bytes()
        return {
            "path": str(target),
            "bytes": len(payload),
            "checksum": hashlib.sha256(payload).hexdigest(),
            "format": "sb3-zip",
        }

    def checkpoint(self) -> dict[str, Any]:
        """JSON summary; the loadable archive lives in the artifact store."""
        return {
            "kind": "inference_artifact",
            "algorithm": self.algorithm_id,
            "params": dict(self.params),
            "diagnostics": dict(self.diagnostics),
            "loadable": self.model is not None,
            "note": (
                "Веса политики сохраняются в SB3-архиве (.zip) с контрольной суммой; "
                "JSON-чекпоинт описывает артефакт, а не заменяет его"
            ),
        }


#: Kept as an alias so older imports (tests, docs) keep working.
PPOAdapter = PolicyAdapter


def _default_eval_freq(total_timesteps: int) -> int:
    """Evaluation cadence that actually fires inside the training budget.

    With the old fixed ``8192`` a 4096-step run never reached its first
    validation check: no early stopping, no best-weights restore, and the
    diagnostics honestly reported ``evaluations=0``. Six checks per budget keeps
    the callback useful without making validation the dominant cost.
    """
    return max(256, int(total_timesteps) // 6)


def _sb3_algorithm(algorithm_id: str) -> tuple[Any, dict[str, Any]]:
    """Import the SB3 class and its conservative default hyper-parameters."""
    if algorithm_id == "PPO":
        from stable_baselines3 import PPO  # noqa: PLC0415

        return PPO, {
            "learning_rate": 3e-4,
            "n_steps": 256,
            "batch_size": 64,
            "gamma": 0.99,
            "gae_lambda": 0.95,
            "ent_coef": 0.0,
            "clip_range": 0.15,
            "target_kl": 0.02,
            "n_epochs": 5,
            "policy_kwargs": {"net_arch": [64, 64]},
        }
    if algorithm_id == "SAC":
        from stable_baselines3 import SAC  # noqa: PLC0415

        return SAC, {
            "learning_rate": 3e-4,
            "buffer_size": 100_000,
            "learning_starts": 200,
            "batch_size": 64,
            "tau": 0.005,
            "gamma": 0.99,
            "train_freq": 1,
            "gradient_steps": 1,
            "policy_kwargs": {"net_arch": [64, 64]},
        }
    if algorithm_id == "TD3":
        from stable_baselines3 import TD3  # noqa: PLC0415

        return TD3, {
            "learning_rate": 3e-4,
            "buffer_size": 100_000,
            "learning_starts": 200,
            "batch_size": 64,
            "tau": 0.005,
            "gamma": 0.99,
            "train_freq": 1,
            "gradient_steps": 1,
            "policy_delay": 2,
            "target_policy_noise": 0.2,
            "target_noise_clip": 0.5,
            "policy_kwargs": {"net_arch": [64, 64]},
        }
    raise ValidationError(
        f"RL-адаптер {algorithm_id!r} не реализован",
        code="unknown_rl_algorithm",
        field_errors=[{"field": "algorithm", "message": algorithm_id, "code": "not_supported"}],
    )


def adjusted_rate(initial: float, current: float, stale: int, improved: bool) -> float:
    """Bound adaptation to [1/8, 1] of the user-specified initial rate."""
    if improved and current < initial:
        return min(initial, current * 1.1)
    if stale >= 2 and stale % 2 == 0:
        return max(initial / 8, current / 2)
    return current


def gpu_available() -> bool:
    try:
        import torch
        return bool(torch.cuda.is_available())
    except (ImportError, RuntimeError, OSError):
        return False


def resolve_training_device(requested: str) -> str:
    if requested not in {"auto", "cpu", "cuda"}:
        raise ValidationError("Устройство обучения: auto, cpu или cuda", code="invalid_training_device")
    if requested == "cpu":
        return "cpu"
    if gpu_available():
        return "cuda"
    if requested == "cuda":
        raise ValidationError(
            "GPU недоступен: проверьте драйвер NVIDIA, CUDA-версию PyTorch и доступ к GPU в контейнере",
            code="gpu_unavailable",
        )
    return "cpu"


def checkpoint_improves(score, active, best_score, best_active, *, prefer_active=False):
    """Research selection distinguishes inactive policies from actual traders.

    Economic performance dominates activity. An active policy is preferred
    only on a tied score; losing trades must not displace cash.
    """
    if best_score is None:
        return True
    if score != best_score:
        return score > best_score
    return bool(prefer_active and active and not best_active)


def _make_eval_callback(
    algorithm_id: str,
    eval_env: PortfolioEnv,
    seed: int,
    *,
    eval_freq: int = 8192,
    patience: int = 4,
) -> Any:
    """Early stopping on the validation window, never on the test tail.

    The callback evaluates the current policy on the validation environment
    every ``eval_freq`` steps, keeps the best weights in a temporary SB3 archive
    and stops after ``patience`` checks without improvement. The best archive is
    restored by :meth:`PolicyAdapter.fit`, so "we save the best model" is a fact
    about the code rather than a sentence in a report (audit R5).

    Evaluation happens on validation only: using the held-out tail here would
    turn the "one evaluation of the frozen candidate" promise into a selection
    loop over the test period.
    """
    from stable_baselines3.common.callbacks import BaseCallback  # noqa: PLC0415

    active_search = algorithm_id == "PPO" and eval_env.config.active_research

    class _ValidationStopping(BaseCallback):  # type: ignore[misc]
        def __init__(self) -> None:
            super().__init__(verbose=0)
            self._traider_best: Any = None
            self._traider_best_score: float | None = None
            self._traider_evaluations = 0
            self._since_improvement = 0
            self._last_rate_step = -1
            self._inactive_checks = 0
            self._best_active = False
            self._seen_active = False
            self._archive_dir = tempfile.mkdtemp(prefix="traider-rl-best-")
            # Full training log: one record per validation pass. A run that ends
            # in the red used to leave no trace of *how* it got there, so
            # "the model is broken" and "the model learned to churn" looked the
            # same from the outside. Each record carries the same metrics the
            # report shows, at the step they were measured.
            self.traider_log: list[dict[str, Any]] = []

        def _evaluate(self) -> dict[str, Any]:
            observation, _info = eval_env.reset(seed=int(seed))
            terminated = truncated = False
            while not (terminated or truncated):
                action = (policy_action(self.model, observation, eval_env.n_instruments)
                          if eval_env.decision_due() else np.zeros(eval_env.action_space.shape))
                observation, _reward, terminated, truncated, _info = eval_env.step(action)
            metrics = eval_env.metrics()
            # Net return after costs, penalised by the realised drawdown: a
            # policy that earns the same with a deeper trough is not better.
            net = float(metrics.get("net_pnl_pct", 0.0) or 0.0)
            drawdown = abs(float(metrics.get("max_drawdown", 0.0) or 0.0))
            return {
                "score": net - 0.25 * drawdown,
                "net_pnl_pct": net,
                "max_drawdown": float(metrics.get("max_drawdown", 0.0) or 0.0),
                "turnover": float(metrics.get("turnover", 0.0) or 0.0),
                "trade_count": int(metrics.get("trade_count", 0) or 0),
                "decisions": int(metrics.get("decisions", 0) or 0),
                "fees_paid": metrics.get("fees_paid"),
                "activity_status": metrics["activity_status"],
                "hold_decisions": metrics["hold_decisions"],
                "entry_requests": metrics["entry_requests"],
            }

        def _on_step(self) -> bool:
            from . import audit
            if self.n_calls % 128 == 0:
                audit.check_cancelled()
            if self.n_calls % max(1, int(eval_freq)) != 0:
                return True
            return self.checkpoint()

        def checkpoint(self) -> bool:
            self._traider_evaluations += 1
            result = self._evaluate()
            score = float(result["score"])
            active = result["trade_count"] > 0
            self._seen_active = self._seen_active or active
            inactive = active_search and not active
            self._inactive_checks = self._inactive_checks + 1 if inactive else 0
            improved = checkpoint_improves(score, active, self._traider_best_score, self._best_active,
                                           prefer_active=active_search)
            from . import audit
            correction = {}
            # SB3 re-applies lr_schedule on each optimizer update. Adjust the
            # schedule, not just the transient optimizer parameter group.
            if (algorithm_id == "PPO" and self.num_timesteps > self._last_rate_step
                    and isinstance(getattr(self.model, "learning_rate", None), (float, int))
                    and self.num_timesteps < getattr(self.model, "_total_timesteps", 0)):
                self._last_rate_step = self.num_timesteps
                initial = float(self.model.learning_rate)
                rate = float(self.model.lr_schedule(1.0))
                updated = (initial if inactive else
                           adjusted_rate(initial, rate, 0 if improved else self._since_improvement+1, improved))
                if active_search:
                    # Entropy controls training exploration only, never forces
                    # an order during deterministic validation or execution.
                    self.model.ent_coef = 0.02 if inactive else 0.002
                    if inactive and hasattr(self.model.policy, "log_std"):
                        import torch
                        with torch.no_grad():
                            self.model.policy.log_std.clamp_(min=-1.8, max=-0.7)
                if rate != updated:
                    # A callable schedule is supported by SB3 2.3+.
                    self.model.lr_schedule = lambda _progress, value=updated: value
                correction = {"learning_rate": rate, "next_learning_rate":updated,
                              "adjustment":"inactive_recovery" if inactive else "plateau" if updated<rate else "recovery" if updated>rate else "unchanged"}
            self.traider_log.append(
                {
                    **correction,
                    "evaluation": self._traider_evaluations,
                    "timesteps": int(self.num_timesteps),
                    **{key: value for key, value in result.items() if key != "score"},
                    "score": round(score, 6),
                    "best_score": round(
                        float(score if improved else self._traider_best_score), 6
                    ),
                    "improved": bool(improved),
                    "since_improvement": 0 if improved else self._since_improvement + 1,
                }
            )
            audit.record("checkpoint",algorithm=algorithm_id,seed=seed,**self.traider_log[-1])
            audit.message(
                f"Валидация · {algorithm_id} · шаг {self.num_timesteps} · "
                f"чистый результат {result['net_pnl_pct']:+.2%} · "
                f"сделок {result['trade_count']} · "
                f"скорость обучения {correction.get('next_learning_rate','—')} · "
                f"решений {result['decisions']} · запросов увеличения {result['entry_requests']} · "
                f"расходы {result['fees_paid']} ₽"
                + (" · Нет исполнений: восстановление исследования" if inactive else "")
            )
            if improved:
                self._traider_best_score = score
                self._best_active = active
                self._since_improvement = 0
                path = Path(self._archive_dir) / "best.zip"
                self.model.save(str(path))
                algorithm, _defaults = _sb3_algorithm(algorithm_id)
                self._traider_best = algorithm.load(str(path), device=self.model.device)
            else:
                self._since_improvement += 1
                if not inactive and self._since_improvement >= max(1, int(patience)):
                    return False
            return True

    return _ValidationStopping()


def _adapter_for(algorithm_id: str) -> PolicyAdapter:
    if algorithm_id not in SUPPORTED_RL:
        raise ValidationError(
            f"RL-адаптер {algorithm_id!r} не реализован",
            code="unknown_rl_algorithm",
            field_errors=[
                {"field": "algorithm", "message": algorithm_id, "code": "not_supported"}
            ],
        )
    return PolicyAdapter(algorithm_id=algorithm_id)


# ---------------------------------------------------------------------------
# Build / train / evaluate
# ---------------------------------------------------------------------------


def build_env(
    *,
    features: np.ndarray,
    prices: np.ndarray,
    available: np.ndarray,
    tradable: np.ndarray,
    costs: BT.CostModel | None = None,
    config: EnvConfig | None = None,
    volumes: np.ndarray | None = None,
    opens: np.ndarray | None = None,
    lows: np.ndarray | None = None,
    start_step: int = 0,
    end_step: int | None = None,
    decision_mask: np.ndarray | None = None,
    rules: TradingRules | None = None,
    sessions: np.ndarray | None = None,
) -> PortfolioEnv:
    """Construct the environment without importing torch/SB3."""
    return PortfolioEnv(
        features=features,
        prices=prices,
        available=available,
        tradable=tradable,
        costs=costs,
        config=config,
        volumes=volumes,
        opens=opens,
        lows=lows,
        start_step=start_step,
        end_step=end_step,
        decision_mask=decision_mask,
        rules=rules,
        sessions=sessions,
    )


def evaluate_policy(
    adapter: PolicyAdapter,
    env: PortfolioEnv,
    *,
    seed: int = 42,
    deterministic: bool = True,
) -> dict[str, Any]:
    """Roll the policy through one environment window and return its metrics."""
    from . import audit
    observation, _info = env.reset(seed=seed)
    tracing = audit.active()
    if tracing:
        audit.record("rollout_start",algorithm=adapter.algorithm_id,seed=seed,instruments=env._instrument_ids())
    terminated = truncated = False
    while not (terminated or truncated):
        action = (adapter.predict(observation, deterministic=deterministic)
                  if not deterministic or tracing or env.decision_due() else np.zeros(env.action_space.shape))
        if tracing:
            step=env._step
            before=env._decisions_made
            target=env.action_to_targets(action)
        observation, _reward, terminated, truncated, _step_info = env.step(action)
        if tracing:
            audit.record("rl_step",decision_step=step,action=action,projected=target,
                         decision=env._decisions_made>before,info=_step_info)
    if tracing:
        for fill in env.history():
            audit.record("fill",fill=fill)
        for skip in env.skipped_events():
            audit.record("skip",detail=skip)
        audit.record("rollout_end",rules=env.gate.to_dict())
    metrics = env.metrics()
    metrics["fills"] = env.history()[:200]
    return metrics


def run_rl(
    *,
    algorithm_id: str,
    features: np.ndarray,
    prices: np.ndarray,
    available: np.ndarray,
    tradable: np.ndarray,
    volumes: np.ndarray | None = None,
    config: EnvConfig | None = None,
    costs: BT.CostModel | None = None,
    total_timesteps: int = 2000,
    seed: int = 42,
    params: dict[str, Any] | None = None,
    eval_features: np.ndarray | None = None,
    eval_prices: np.ndarray | None = None,
    eval_available: np.ndarray | None = None,
    eval_tradable: np.ndarray | None = None,
    eval_volumes: np.ndarray | None = None,
    decision_mask: np.ndarray | None = None,
    eval_decision_mask: np.ndarray | None = None,
    rules: TradingRules | None = None,
    sessions: np.ndarray | None = None,
    eval_sessions: np.ndarray | None = None,
) -> tuple[PolicyAdapter, dict[str, Any]]:
    """Train one RL policy on a train window and evaluate it on a validation one."""
    require_rl_dependencies(algorithm_id)
    env = build_env(
        features=features,
        prices=prices,
        available=available,
        tradable=tradable,
        costs=costs,
        config=config,
        volumes=volumes,
        decision_mask=decision_mask,
        rules=rules,
        sessions=sessions,
    )
    eval_env = None
    if eval_features is not None and eval_prices is not None:
        eval_env = build_env(
            features=eval_features,
            prices=eval_prices,
            available=eval_available
            if eval_available is not None
            else np.ones_like(eval_prices, dtype=bool),
            tradable=eval_tradable
            if eval_tradable is not None
            else np.ones_like(eval_prices, dtype=bool),
            costs=costs,
            config=config,
            volumes=eval_volumes,
            decision_mask=eval_decision_mask,
            rules=rules,
            sessions=eval_sessions,
        )
    adapter = _adapter_for(algorithm_id)
    adapter.params = dict(params or {})
    adapter.fit(
        env,
        total_timesteps=total_timesteps,
        seed=seed,
        eval_env=eval_env,
    )
    target = eval_env or env
    metrics = evaluate_policy(adapter, target, seed=seed)
    return adapter, metrics


def run_ppo(**kwargs: Any) -> tuple[PolicyAdapter, PortfolioEnv, dict[str, Any]]:
    """Backward-compatible PPO entry point (returns adapter, env, metrics)."""
    algorithm_id = str(kwargs.pop("algorithm_id", "PPO"))
    adapter, metrics = run_rl(algorithm_id=algorithm_id, **kwargs)
    env = build_env(
        features=kwargs["features"],
        prices=kwargs["prices"],
        available=kwargs["available"],
        tradable=kwargs["tradable"],
        costs=kwargs.get("costs"),
        config=kwargs.get("config"),
        volumes=kwargs.get("volumes"),
    )
    return adapter, env, metrics


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------


def save_policy_artifact(
    adapter: PolicyAdapter,
    *,
    config: EnvConfig,
    feature_ids: Sequence[str],
    dataset_hash: str,
    experiment_id: str,
) -> dict[str, Any]:
    """Persist the loadable archive plus a manifest into the artifact store."""
    from ..cache import CacheKey, get_artifact_cache  # noqa: PLC0415

    cache = get_artifact_cache()
    with tempfile.TemporaryDirectory(prefix="traider-rl-") as tmp:
        facts = adapter.save(Path(tmp) / f"{adapter.algorithm_id.lower()}-policy")
        payload = Path(facts["path"]).read_bytes()
    manifest = {
        "algorithm": adapter.algorithm_id,
        "experiment_id": experiment_id,
        "dataset_hash": dataset_hash,
        "feature_ids": [str(item) for item in feature_ids],
        "instrument_ids": list(config.instrument_ids),
        "lots": [int(item) for item in config.lots],
        "observation_size": config.observation_size,
        "n_actions": config.n_actions,
        "environment": config.to_dict(),
        "params": dict(adapter.params),
        "checksum": facts["checksum"],
        "bytes": facts["bytes"],
        "format": facts["format"],
        "impl_version": RL_IMPL_VERSION,
    }
    key = CacheKey(
        dataset_hash=dataset_hash or experiment_id,
        level="tensor",
        impl_version=RL_IMPL_VERSION,
        fold="policy",
        extra=(("algorithm", adapter.algorithm_id), ("kind", "policy"), ("checksum", facts["checksum"])),
    )
    row = cache.put_bytes(
        key,
        payload,
        suffix=".zip",
        dependencies=[experiment_id, dataset_hash],
        pin=True,
    )
    manifest["artifact_id"] = str(row.get("artifact_id") or "")
    manifest["cache_key"] = str(row.get("cache_key") or key.digest())
    manifest["path"] = str(row.get("path") or "")
    return manifest


def load_policy_artifact(
    manifest: dict[str, Any],
    *,
    env: PortfolioEnv | None = None,
) -> dict[str, Any]:
    """Load the archive in a fresh object and verify it predicts."""
    algorithm_id = str(manifest.get("algorithm") or "PPO")
    require_rl_dependencies(algorithm_id)
    from ..cache import get_artifact_cache  # noqa: PLC0415

    path = Path(str(manifest.get("path") or ""))
    if not path.exists():
        raise ValidationError(
            "файл артефакта модели не найден",
            code="artifact_missing",
            details={"path": str(path)},
        )
    payload = path.read_bytes()
    checksum = hashlib.sha256(payload).hexdigest()
    expected = str(manifest.get("checksum") or "")
    if expected and checksum != expected:
        raise ValidationError(
            "контрольная сумма артефакта не совпадает",
            code="artifact_checksum_mismatch",
            details={"expected": expected, "actual": checksum},
        )
    algorithm, _defaults = _sb3_algorithm(algorithm_id)
    with tempfile.TemporaryDirectory(prefix="traider-rl-load-") as tmp:
        target = Path(tmp) / "policy.zip"
        target.write_bytes(payload)
        model = algorithm.load(str(target), device="cpu", env=DecisionEnv(env) if env is not None and env.config.categorical else env)
    observation = (
        env.reset(seed=0)[0]
        if env is not None
        else np.zeros(int(manifest.get("observation_size") or 1), dtype=np.float64)
    )
    action = policy_action(model, observation, len(manifest.get("instrument_ids", [])) or int(manifest.get("n_actions", 2))-2)
    return {
        "algorithm": algorithm_id,
        "checksum": checksum,
        "observation": [round(float(item), 8) for item in np.asarray(observation).ravel()[:16]],
        "action": [round(float(item), 8) for item in np.asarray(action).ravel()[:16]],
        "loaded": True,
        "artifact_id": manifest.get("artifact_id", ""),
        "cache": bool(get_artifact_cache()),
    }


def describe_capability(algorithm_id: str = "PPO") -> dict[str, Any]:
    """Honest capability descriptor for the catalog and preflight."""
    spec = get_algorithm(algorithm_id)
    report = dependency_report()
    if spec is None:
        return {
            "algorithm_id": algorithm_id,
            "available": False,
            "reason": "unknown algorithm",
        }
    missing = [module for module in spec.requires if not report.get(module, False)]
    return {
        "algorithm_id": algorithm_id,
        "status": spec.status,
        "available": spec.status == "available" and not missing,
        "reason": spec.reason,
        "missing": missing,
        "requires": list(spec.requires),
        "action_space": {"type": "Box", "shape": [None], "cash_slot": True},
        "post_processing": ["lot_rounding", "risk_projection"],
        "artifacts": ["sb3-zip", "manifest-json"],
    }


def gymnasium_register() -> bool:
    """Register the env with Gymnasium when available; ``False`` if absent."""
    try:  # noqa: SIM105 - explicit branch reads better than suppress
        import gymnasium  # noqa: PLC0415
    except ImportError:
        return False
    from gymnasium.envs.registration import register  # noqa: PLC0415

    with _suppress():
        register(id="TraiderPortfolio-v1", entry_point="traider.research.rl:PortfolioEnv")
    _ = gymnasium
    return True


def check_env(env: PortfolioEnv) -> dict[str, Any]:
    """Run Gymnasium's own contract check when the extra is installed."""
    report: dict[str, Any] = {"checked": False, "warnings": [], "errors": []}
    try:  # noqa: PLC0415
        from stable_baselines3.common.env_checker import check_env as sb3_check  # noqa: PLC0415
    except ImportError:
        report["warnings"].append("stable_baselines3 не установлен: check_env пропущен")
        return report
    import warnings as warnings_module

    with warnings_module.catch_warnings(record=True) as captured:
        warnings_module.simplefilter("always")
        sb3_check(env, warn=True, skip_render_check=True)
    report["checked"] = True
    report["warnings"] = [str(item.message) for item in captured]
    return report


class _suppress:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc_info: Any) -> bool:
        return True


def manifest_digest(manifest: dict[str, Any]) -> str:
    material = json.dumps(
        {key: manifest.get(key) for key in sorted(manifest) if key not in {"path", "cache_key"}},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


__all__ = [
    "RL_IMPL_VERSION",
    "SUPPORTED_RL",
    "EnvConfig",
    "PPOAdapter",
    "PolicyAdapter",
    "PortfolioEnv",
    "build_env",
    "check_env",
    "describe_capability",
    "evaluate_policy",
    "gymnasium_register",
    "load_policy_artifact",
    "manifest_digest",
    "require_rl_dependencies",
    "run_ppo",
    "run_rl",
    "save_policy_artifact",
]
