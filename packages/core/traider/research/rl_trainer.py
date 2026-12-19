"""``rl_train`` job handler: PPO / SAC / TD3 on the shared execution engine.

The research pipeline for supervised models (``train_experiment``) evaluates a
score → weight → portfolio chain. Portfolio RL needs the same chain with the
policy inside it, so this handler reuses the trainer's panel and folds and only
replaces "fit a scorer" with "train a policy <-> simulate".

Honesty rules, mirroring the supervised trainer:

* **chronological folds** — the policy is trained on a fold's train window and
  evaluated on its validation window; the held-out test tail is touched once,
  after every decision is made;
* **one simulator** — training, validation and the benchmarks all run through
  :mod:`traider.research.execution`, so lots, cash, fees and partial fills are
  identical (an RL metric cannot come from a different arithmetic);
* **a loadable artifact** — the policy is written as an SB3 ``.zip`` with a
  SHA-256 manifest; ``checkpoint_kind="inference_artifact"`` means "this can be
  loaded and predicted", never "training resumes exactly";
* **several seeds** — one seed is a sample, not evidence, so the payload reports
  every seed's validation metrics and their spread.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import numpy as np

from ..causality import PurgeRule
from ..db import get_databases
from ..errors import TraiderError, ValidationError
from ..ids import experiment_id as new_experiment_id
from ..ids import model_id as new_model_id
from ..jobs import JobCancelled, JobContext, register_handler
from ..timeutil import utc_now_iso
from . import backtest as BT
from . import features as F
from . import fees as FEES
from . import graph as G
from . import presets as RP
from . import rl
from . import splits as S
from . import trainer as T
from .fees import DEFAULT_COMMISSION_BPS, DEFAULT_SLIPPAGE_BPS
from .registry import get_algorithm
from .trading_rules import (
    DEFAULT_BAND,
    DEFAULT_MIN_HOLD_BARS,
    DEFAULT_REBALANCE_BARS,
    DEFAULT_TURNOVER_CAP,
    TradingGate,
    TradingRules,
)

RL_TRAINER_IMPL_VERSION = "3"
MAX_RL_SEEDS = 3


@dataclass(slots=True)
class RLConfig:
    dataset: str
    algorithm: str = "PPO"
    preset: str = "technical"
    feature_ids: list[str] = field(default_factory=list)
    n_folds: int = 3
    horizon_bars: int = 3
    interval_min: int = 5
    test_fraction: float = 0.2
    seed: int = 42
    seeds: int = 1
    total_timesteps: int = 32768
    commission_bps: float = 5.0
    slippage_bps: float = 2.0
    max_participation: float = 0.10
    initial_cash: str = "1000000"
    max_position_weight: float = 0.20
    max_gross_exposure: float = 0.85
    max_positions: int = 10
    stop_loss_pct: float = 0.0
    graph: dict[str, Any] | None = None
    params: dict[str, Any] = field(default_factory=dict)
    fee_profile: FEES.FeeProfile | None = None
    #: Trading rules shared with the benchmarks and the paper executor.
    min_hold_bars: int = DEFAULT_MIN_HOLD_BARS
    rebalance_bars: int = DEFAULT_REBALANCE_BARS
    min_weight_band: float = DEFAULT_BAND
    turnover_daily_cap: float = DEFAULT_TURNOVER_CAP
    research_preset: str | None = None
    preset_notes: list[str] = field(default_factory=list)
    active_research: bool = False

    def effective(self) -> dict[str, Any]:
        profile = self.fee_profile or FEES.symmetric_profile(
            commission_bps=self.commission_bps, slippage_bps=self.slippage_bps
        )
        return {
            "impl_version": RL_TRAINER_IMPL_VERSION,
            "dataset": self.dataset,
            "algorithm": self.algorithm,
            "preset": self.preset,
            "feature_ids": list(self.feature_ids),
            "folds": {
                "n_folds": self.n_folds,
                "horizon_bars": self.horizon_bars,
                "test_fraction": self.test_fraction,
                "chronological": True,
            },
            "execution": {
                "commission_bps": self.commission_bps,
                "slippage_bps": self.slippage_bps,
                "max_participation": self.max_participation,
                "initial_cash": self.initial_cash,
                "latency_steps": 1,
            },
            "fee_profile": profile.to_dict(),
            "risk": {
                "max_position_weight": self.max_position_weight,
                "max_gross_exposure": self.max_gross_exposure,
                "max_positions": self.max_positions,
                "stop_loss_pct": self.stop_loss_pct,
            },
            "rl": {
                "total_timesteps": self.total_timesteps,
                "seeds": self.seeds,
                "seed": self.seed,
                "params": dict(self.params),
            },
            "trading_rules": TradingRules(
                rebalance_bars=self.rebalance_bars,
                min_hold_bars=self.min_hold_bars,
                min_weight_band=self.min_weight_band,
                turnover_daily_cap=self.turnover_daily_cap,
            ).to_dict(),
            "normalization": "standard",
            "research_preset": self.research_preset,
            "preset_notes": list(self.preset_notes),
            "active_research": self.active_research,
        }


def config_from_request(payload: dict[str, Any]) -> RLConfig:
    if not isinstance(payload, dict):
        raise ValidationError("request задачи должен быть объектом", code="invalid_request")
    algorithm = str(payload.get("algorithm") or payload.get("algorithms") or "PPO")
    if algorithm not in rl.SUPPORTED_RL:
        raise ValidationError(
            f"алгоритм {algorithm!r} не является RL-адаптером",
            code="not_rl_algorithm",
            field_errors=[
                {"field": "algorithm", "message": algorithm, "code": "not_supported"}
            ],
            details={"supported": list(rl.SUPPORTED_RL)},
        )
    spec = get_algorithm(algorithm)
    if spec is None or spec.status != "available":
        raise ValidationError(
            f"алгоритм {algorithm!r} недоступен",
            code="algorithm_not_implemented",
        )
    dataset = str(payload.get("dataset") or payload.get("manifest_id") or "").strip()
    if not dataset:
        raise ValidationError(
            "не выбран набор данных",
            code="no_dataset",
            field_errors=[{"field": "dataset", "message": "required", "code": "required"}],
        )
    graph_payload = payload.get("graph") if isinstance(payload.get("graph"), dict) else None
    preset = str(payload.get("preset") or "technical")
    feature_ids = [str(item) for item in (payload.get("feature_ids") or ())]
    if not feature_ids:
        if graph_payload:
            graph = G.FeatureGraph.from_dict(graph_payload)
            feature_ids = list(G.validate_graph(graph).feature_ids)
        elif preset in F.PRESETS:
            feature_ids = list(F.preset_features(preset))
    if not feature_ids:
        raise ValidationError(
            "в задаче не указаны признаки",
            code="no_features",
            field_errors=[{"field": "features", "message": "empty", "code": "required"}],
        )
    params = payload.get("params")
    merged_params = dict(spec.default_params)
    if isinstance(params, dict):
        merged_params.update(params)
    if merged_params.get("device") not in (None, "auto", "cpu"):
        rl.resolve_training_device(str(merged_params["device"]))
    total = int(payload.get("total_timesteps") or merged_params.get("total_timesteps") or 32768)
    # An explicit 0 bps is a value: "or 5.0" turned a free diagnostic run into a
    # charged one. Only an absent field falls back to the default.
    fee_profile = FEES.profile_from_payload(
        payload,
        default_commission_bps=DEFAULT_COMMISSION_BPS,
        default_slippage_bps=DEFAULT_SLIPPAGE_BPS,
    )
    research_preset = str(payload.get("research_preset") or "").strip() or None
    try:
        resolved = RP.resolve_run_limits(research_preset, payload)
    except KeyError:
        raise ValidationError(
            f"неизвестный исследовательский пресет {research_preset!r}",
            code="unknown_research_preset",
            field_errors=[
                {
                    "field": "research_preset",
                    "message": "preset not found",
                    "code": "unknown",
                }
            ],
        ) from None
    if resolved.get("blocked"):
        raise ValidationError(
            "лимиты шире исследовательского пресета",
            code="preset_limit_conflict",
            field_errors=[
                {"field": "risk_limits", "message": message, "code": "conflict"}
                for message in resolved["blocked"]
            ],
        )
    # The preset also owns the exposure ceiling: a policy trained under "Контроль"
    # must not take a 25 % single position because the browser asked for it.
    preset_limits = resolved.get("risk_limits") or {}
    # Match the chosen preset instead of quietly capping it at the old defaults.
    position_cap = _number(payload, "max_position_weight", float(preset_limits.get("max_position_weight", 0.20)))
    gross_cap = _number(payload, "max_gross_exposure", float(preset_limits.get("max_gross_exposure", 0.85)))
    if preset_limits:
        position_cap = min(position_cap, float(preset_limits.get("max_position_weight", position_cap)))
        gross_cap = min(gross_cap, float(preset_limits.get("max_gross_exposure", gross_cap)))
    return RLConfig(
        dataset=dataset,
        algorithm=algorithm,
        preset=preset,
        feature_ids=feature_ids,
        n_folds=max(1, int(payload.get("n_folds") or 3)),
        horizon_bars=max(
            1, int(resolved.get("horizon_bars") or payload.get("horizon_bars") or 3)
        ),
        interval_min=max(1, int(payload.get("interval_min") or 5)),
        test_fraction=float(payload.get("test_fraction") or 0.2),
        seed=int(payload.get("seed") or 42),
        seeds=max(1, min(MAX_RL_SEEDS, int(payload.get("seeds") or 1))),
        total_timesteps=max(256, total),
        commission_bps=float(fee_profile.buy_bps),
        slippage_bps=float(fee_profile.slippage_buy_bps),
        max_participation=_number(payload, "max_participation", 0.10),
        initial_cash=str(payload.get("initial_cash") or "1000000"),
        max_position_weight=position_cap,
        stop_loss_pct=max(0.0, min(1.0, _number(payload, "stop_loss_pct", float(preset_limits.get("stop_loss_pct", 0.0))))),
        max_gross_exposure=gross_cap,
        max_positions=max(
            1,
            int(
                resolved.get("top_k")
                or payload.get("max_positions")
                or payload.get("top_k")
                or 10
            ),
        ),
        graph=graph_payload,
        params=merged_params,
        fee_profile=fee_profile,
        active_research=bool(resolved.get("active_research")),
        min_hold_bars=0 if resolved.get("active_research") else max(0, int(payload.get("min_hold_bars", DEFAULT_MIN_HOLD_BARS))),
        rebalance_bars=int(
            resolved.get("rebalance_bars")
            or max(1, int(payload.get("rebalance_bars", DEFAULT_REBALANCE_BARS)))
        ),
        min_weight_band=float(
            resolved.get("min_weight_band")
            if resolved.get("min_weight_band") is not None
            else _number(payload, "min_weight_band", DEFAULT_BAND)
        ),
        turnover_daily_cap=float(
            resolved.get("turnover_daily_cap")
            if resolved.get("turnover_daily_cap") is not None
            else _number(payload, "turnover_daily_cap", DEFAULT_TURNOVER_CAP)
        ),
        research_preset=str(resolved.get("applied") or "") or None,
        preset_notes=list(resolved.get("notes") or []),
    )


def _number(payload: dict[str, Any], key: str, default: float) -> float:
    """Read a numeric field where an explicit ``0`` must survive."""
    raw = payload.get(key)
    if raw is None:
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


# ---------------------------------------------------------------------------
# Dense windows from the sparse panel
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class DenseWindow:
    """A contiguous slice of the panel as dense ``[steps, instruments]`` arrays."""

    features: np.ndarray
    prices: np.ndarray
    available: np.ndarray
    tradable: np.ndarray
    volumes: np.ndarray | None
    start: int
    end: int
    #: Steps this window is allowed to *decide* on. ``DenseWindow`` slices a
    #: continuous range (the environment needs one), but the fold only owns some
    #: of those steps; the rest are holes the policy must not trade (audit R2).
    decision_mask: np.ndarray | None = None
    #: Dense session id per step, so the environment knows when a day starts.
    sessions: np.ndarray | None = None
    lots: tuple[int, ...] = ()
    ids: tuple[str, ...] = ()

    @property
    def n_steps(self) -> int:
        return int(self.end - self.start + 1)

    def mask_for(self, steps: np.ndarray) -> np.ndarray:
        """Boolean mask of ``self``'s local positions that belong to ``steps``."""
        positions = np.asarray(steps, dtype=np.int64) - int(self.start)
        mask = np.zeros(self.n_steps, dtype=bool)
        valid = positions[(positions >= 0) & (positions < self.n_steps)]
        mask[valid] = True
        return mask


def normalize_features(
    panel: T.Panel,
    features: np.ndarray,
    *,
    train_indices: np.ndarray,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Standardise observed feature cells with statistics fitted on train only.

    The policy used to consume raw feature magnitudes: a 5-minute return is
    ``1e-3`` while a volume ratio is ``1e1``, so the first layers of the network
    saw a single dominant input and every algorithm collapsed to a constant
    action (audit R3). Missing cells stay missing by construction: only the
    ``(step, instrument)`` pairs that the panel actually carries are touched,
    the zero-filled holes keep their availability mask.

    The statistics are returned so the artifact can restore them at inference.
    """
    rows = np.asarray(train_indices, dtype=np.int64)
    if rows.size == 0:
        stats = {
            "kind": "standard",
            "mean": np.zeros(features.shape[-1], dtype=np.float64),
            "scale": np.ones(features.shape[-1], dtype=np.float64),
            "n_train": 0,
            "keep": np.ones(features.shape[-1], dtype=bool),
            "clip": 8,
            "fitted_on": "train_only",
        }
        return features.copy(), stats
    train_matrix = np.asarray(panel.matrix[rows], dtype=np.float64)
    train_matrix = np.where(np.isfinite(train_matrix), train_matrix, np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = np.nanmean(train_matrix, axis=0)
        std = np.nanstd(train_matrix, axis=0)
    mean = np.nan_to_num(mean, nan=0.0, posinf=0.0, neginf=0.0)
    # A constant column carries no information; a scale of 1 keeps it inert
    # instead of turning it into NaN or amplifying rounding noise.
    std = np.nan_to_num(std, nan=0.0, posinf=0.0, neginf=0.0)
    scale = np.where(std > 1e-12, std, 1.0)
    # Stable dimensionality for persisted policies. Drop only constant and
    # almost perfectly correlated columns using training observations.
    keep = std > 1e-12
    sample = np.nan_to_num((train_matrix[::max(1, len(train_matrix)//100_000)] - mean) / scale)
    indices = np.flatnonzero(keep)
    if len(indices) > 1 and len(sample) > 2:
        corr = np.corrcoef(sample[:, indices], rowvar=False)
        for pos, index in enumerate(indices):
            if any(keep[prev] and abs(corr[pos, k]) >= .995 for k, prev in enumerate(indices[:pos])):
                keep[index] = False
    result = np.zeros_like(features, dtype=float)
    observed = (panel.step_index, panel.step_instrument)
    result[observed] = np.where(keep, ((features[observed] - mean) / scale).clip(-8,8), 0.0)
    stats = {
        "kind": "standard",
        "mean": mean,
        "scale": scale,
        "keep": keep,
        "clip": 8,
        "n_train": int(rows.size),
        "fitted_on": "train_only",
    }
    return result, stats


def apply_policy_scaler(panel, features, scaler):
    mean = np.asarray(scaler["mean"], dtype=float)
    scale = np.asarray(scaler["scale"], dtype=float)
    if (mean.shape != (features.shape[-1],) or mean.shape != scale.shape
            or not np.isfinite([mean, scale]).all() or np.any(scale <= 0)):
        raise ValueError("invalid policy scaler")
    result = np.zeros_like(features, dtype=float)
    idx = (panel.step_index, panel.step_instrument)
    values = (features[idx] - mean) / scale
    if "keep" in scaler:
        keep = np.asarray(scaler["keep"], dtype=bool)
        if keep.shape != mean.shape:
            raise ValueError("invalid feature mask")
        values = np.where(keep, values.clip(-float(scaler.get("clip",8)), float(scaler.get("clip",8))), 0.0)
    result[idx] = values
    return result


def dense_arrays(panel: T.Panel) -> tuple[np.ndarray, np.ndarray | None]:
    """Expand the sparse panel matrix into ``[steps, instruments, features]``.

    The panel stores only rows that have a label, so it is sparse in time. The
    environment needs a dense grid; a missing (instrument, step) cell is filled
    with zeros **and** flagged by the availability mask, so the policy can tell
    "no observation" from "observation equals zero".
    """
    n_steps = panel.prices.shape[0]
    n_instruments = len(panel.instrument_ids)
    n_features = max(1, panel.matrix.shape[1])
    features = np.zeros((n_steps, n_instruments, n_features), dtype=np.float64)
    features[panel.step_index, panel.step_instrument, :] = np.nan_to_num(
        panel.matrix, nan=0.0, posinf=0.0, neginf=0.0
    )
    volumes: np.ndarray | None = None
    if "volume" in panel.frame.columns:
        volumes = np.zeros((n_steps, n_instruments), dtype=np.float64)
        raw = panel.frame.select(["volume"]).to_numpy().reshape(-1)
        volumes[panel.step_index, panel.step_instrument] = np.nan_to_num(
            raw.astype(np.float64), nan=0.0
        )
    return features, volumes


def window_of(
    panel: T.Panel,
    features: np.ndarray,
    volumes: np.ndarray | None,
    steps: np.ndarray,
) -> DenseWindow:
    """Slice the dense arrays to the contiguous step range covering ``steps``.

    The environment needs a continuous grid, but the fold owns only the steps in
    ``steps``. Those two facts used to be conflated: the window admitted every
    step between ``min`` and ``max``, so on a sparse panel the policy decided on
    bars it had never observed (their features were zero-filled) and the
    benchmarks were compared against a policy that traded far more often than
    they did (audit R2). The mask and the session clock travel with the window.
    """
    if steps.size == 0:
        raise ValidationError("пустое окно наблюдений", code="empty_window")
    start = int(np.min(steps))
    end = int(np.max(steps))
    if end - start < 1:
        raise ValidationError(
            "для RL нужно минимум два шага в окне",
            code="window_too_short",
            details={"start": start, "end": end},
        )
    window = DenseWindow(
        features=features[start : end + 1],
        prices=panel.prices[start : end + 1],
        available=panel.available[start : end + 1],
        tradable=panel.tradable[start : end + 1],
        volumes=None if volumes is None else volumes[start : end + 1],
        lots=tuple(panel.lots),
        ids=tuple(panel.instrument_ids),
        start=start,
        end=end,
    )
    window.decision_mask = window.mask_for(np.unique(np.asarray(steps, dtype=np.int64)))
    window.sessions = step_sessions(panel)[start : end + 1]
    return window


def step_sessions(panel: T.Panel) -> np.ndarray:
    """Session id per dense step, from the panel's own bar timestamps."""
    cached = getattr(panel, "_step_sessions", None)
    if cached is not None:
        return cached
    from .trading_rules import session_of

    sessions = session_of(list(panel.steps))
    try:
        panel._step_sessions = sessions  # type: ignore[attr-defined]
    except (AttributeError, TypeError):  # pragma: no cover - slots panel
        pass
    return sessions


def env_config(config: RLConfig, panel: T.Panel) -> rl.EnvConfig:
    profile = config.fee_profile or FEES.symmetric_profile(
        commission_bps=config.commission_bps, slippage_bps=config.slippage_bps
    )
    return rl.EnvConfig(
        active_research=config.active_research,
        memory_lags=((1, 2, 3, 6, 12, 24) if config.params.get("architecture") in ("hierarchical", "hrm", "hrm_context") else (1, 3, 6))
            if config.algorithm == "PPO" and config.active_research
            and config.params.get("architecture", "temporal") in ("temporal", "categorical", "hierarchical", "hrm", "hrm_context") else (),
        categorical=config.algorithm == "PPO" and config.active_research and config.params.get("architecture") in ("categorical", "hierarchical", "hrm", "hrm_context"),
        hierarchical=config.algorithm == "PPO" and config.active_research and config.params.get("architecture") in ("hierarchical", "hrm", "hrm_context"),
        max_hold_bars=max(1,min(config.horizon_bars,360//config.interval_min)) if config.params.get("architecture") in ("hierarchical", "hrm", "hrm_context") or config.research_preset in {"autonomous","scalp_policy","intraday_policy","focus_policy"} else 0,
        portfolio_context=config.params.get("architecture") == "hrm_context",
        return_feature_index=panel.feature_ids.index("ret_1") if "ret_1" in panel.feature_ids else -1,
        stop_loss_pct=config.stop_loss_pct,
        n_instruments=len(panel.instrument_ids),
        n_features=max(1, panel.matrix.shape[1]),
        commission_bps=float(profile.buy_bps),
        slippage_bps=float(profile.slippage_buy_bps),
        commission_sell_bps=float(profile.sell_bps),
        slippage_sell_bps=float(profile.slippage_sell_bps),
        fee_profile=profile.to_dict(),
        max_participation=config.max_participation,
        max_position_weight=config.max_position_weight,
        max_gross_exposure=config.max_gross_exposure,
        max_positions=config.max_positions,
        initial_cash=float(config.initial_cash),
        seed=config.seed,
        latency_steps=1,
        lots=tuple(int(item) for item in panel.lots),
        instrument_ids=tuple(str(item) for item in panel.instrument_ids),
    )


def _env(window: DenseWindow, config: rl.EnvConfig, rules: TradingRules | None = None) -> rl.PortfolioEnv:
    if window.features.ndim == 2:
        features = window.features[:, :, None]
    else:
        features = window.features
    return rl.build_env(
        features=features,
        prices=window.prices,
        available=window.available,
        tradable=window.tradable,
        volumes=window.volumes,
        config=config,
        decision_mask=window.decision_mask,
        rules=rules,
        sessions=window.sessions,
    )


def _window_labels(panel: T.Panel, window: "DenseWindow") -> dict[str, str]:
    """Resolve the fill log's instrument keys to tickers.

    The environment is built with the panel's own ``instrument_ids``, which are
    opaque hashes. A report that lists «inst_249e34841ba787bd90df» per row cannot
    be audited, so the same directory lookup the supervised report uses maps
    them to MOEX tickers. ``asset_N`` keys are kept as a defensive case for a
    window built without ids.
    """
    panel_labels = T._instrument_labels(panel)
    labels = {str(name): panel_labels.get(str(name), str(name)) for name in panel.instrument_ids}
    for index in range(window.prices.shape[1]):
        labels.setdefault(f"asset_{index}", f"asset_{index}")
    return labels


def _benchmarks(
    window: DenseWindow,
    *,
    config: RLConfig,
    decision_steps: np.ndarray,
    rules: TradingRules | None = None,
) -> dict[str, Any]:
    """Cash / equal / momentum on the same window, bars and engine as the policy.

    The mask handed to the backtest is the *same* rebalance schedule the policy
    runs on. A benchmark that rebalanced on every bar while the policy was
    throttled (or the other way round) would compare two different trading
    frequencies and call the difference alpha.
    """
    active = rules or TradingRules()
    mask = np.zeros(window.n_steps, dtype=bool)
    gated = TradingGate(rules=active)
    for step in np.unique(np.asarray(decision_steps, dtype=np.int64)):
        position = int(step) - window.start
        if not 0 <= position < window.n_steps:
            continue
        session = int(window.sessions[position]) if window.sessions is not None else 0
        if gated.due(int(step), session):
            mask[position] = True
    profile = config.fee_profile or FEES.symmetric_profile(
        commission_bps=config.commission_bps, slippage_bps=config.slippage_bps
    )
    costs = BT.cost_model_from_profile(
        profile,
        max_participation=config.max_participation,
        initial_cash=Decimal(config.initial_cash),
        latency_steps=1,
    )
    results: dict[str, Any] = {}
    n_steps, n_instruments = window.prices.shape
    for kind in ("cash", "equal", "equal_buy_hold", "momentum"):
        scores = None
        if kind == "momentum":
            scores = _momentum_scores(window.prices, lookback=20)
        weights = BT.benchmark_weights(
            n_steps, n_instruments, kind=kind, scores=scores, top_k=config.max_positions
        )
        if kind == "equal_buy_hold":
            # One purchase, then hold: the same "buy the basket and do nothing"
            # baseline the supervised path reports. Without it the policy was
            # compared only against strategies that also trade every few bars,
            # so beating them said nothing about beating a passive investor.
            single = np.zeros(n_steps, dtype=bool)
            start = int(np.min(np.asarray(decision_steps, dtype=np.int64))) - window.start
            start = min(max(0, start), max(0, n_steps - 1))
            single[start] = True
            weights = np.zeros((n_steps, n_instruments), dtype=np.float64)
            weights[start, :] = 1.0 / n_instruments
            outcome = BT.simulate_portfolio(
                {},
                weights,
                prices=window.prices,
                available=window.available,
                decision_mask=single,
                instrument_ids=list(window.ids) or [f"asset_{index}" for index in range(n_instruments)],
                lots=list(window.lots) or [1] * n_instruments,
                costs=costs,
                volumes=window.volumes,
            )
        else:
            outcome = BT.simulate_portfolio(
                {},
                weights,
                prices=window.prices,
                available=window.available,
                decision_mask=mask,
                sessions=window.sessions,
                rules=active,
                instrument_ids=list(window.ids) or [f"asset_{index}" for index in range(n_instruments)],
                lots=list(window.lots) or [1] * n_instruments,
                costs=costs,
                volumes=window.volumes,
            )
        results[kind] = outcome.metrics
    return results


def _momentum_scores(prices: np.ndarray, *, lookback: int = 20) -> np.ndarray:
    n_steps, n_instruments = prices.shape
    scores = np.full((n_steps, n_instruments), np.nan, dtype=np.float64)
    for step in range(lookback, n_steps):
        past = prices[step - lookback]
        current = prices[step]
        with np.errstate(invalid="ignore", divide="ignore"):
            change = current / past - 1.0
        scores[step] = np.where(np.isfinite(change), change, np.nan)
    return scores


# ---------------------------------------------------------------------------
# One fold
# ---------------------------------------------------------------------------


def steps_of(panel: T.Panel, rows: np.ndarray) -> np.ndarray:
    """Map panel *row* indices to decision *step* indices.

    ``Fold.train_indices`` selects rows of the labeled panel, while the
    environment works on the dense step grid. Using row positions as steps
    silently slices the wrong window, so the mapping lives in one place.
    """
    rows = np.asarray(rows, dtype=np.int64)
    if rows.size == 0:
        return np.empty(0, dtype=np.int64)
    return np.asarray(panel.step_index[rows], dtype=np.int64)


def run_rl_fold(
    config: RLConfig,
    *,
    panel: T.Panel,
    features: np.ndarray,
    volumes: np.ndarray | None,
    fold: S.Fold,
    seed: int,
) -> dict[str, Any]:
    train_steps = steps_of(panel, np.asarray(fold.train_indices))
    validation_steps = steps_of(panel, np.asarray(fold.validation_indices))
    # Standardise once per fold, on train rows only, then slice both windows:
    # the policy and its evaluation must see the same transform (audit R3).
    scaled_features, scaler_stats = normalize_features(
        panel, features, train_indices=np.asarray(fold.train_indices, dtype=np.int64)
    )
    train_window = window_of(panel, scaled_features, volumes, train_steps)
    validation_window = window_of(panel, scaled_features, volumes, validation_steps)
    env_cfg = env_config(config, panel)
    # One rule set for the environment and the benchmarks: the comparison is
    # only meaningful if both pay the same commissions on the same bars.
    rules = TradingRules(
        rebalance_bars=int(config.rebalance_bars),
        min_hold_bars=int(config.min_hold_bars),
        min_weight_band=float(config.min_weight_band),
        turnover_daily_cap=float(config.turnover_daily_cap),
    )
    adapter, metrics = rl.run_rl(
        algorithm_id=config.algorithm,
        features=train_window.features,
        prices=train_window.prices,
        available=train_window.available,
        tradable=train_window.tradable,
        volumes=train_window.volumes,
        config=env_cfg,
        total_timesteps=config.total_timesteps,
        seed=seed,
        params=dict(config.params),
        eval_features=validation_window.features,
        eval_prices=validation_window.prices,
        eval_available=validation_window.available,
        eval_tradable=validation_window.tradable,
        eval_volumes=validation_window.volumes,
        decision_mask=train_window.decision_mask,
        eval_decision_mask=validation_window.decision_mask,
        rules=rules,
        sessions=train_window.sessions,
        eval_sessions=validation_window.sessions,
    )
    benchmarks = _benchmarks(
        validation_window,
        config=config,
        decision_steps=validation_steps,
        rules=rules,
    )
    return {
        "fold": int(fold.fold_index),
        "equity_points": int(metrics.get("steps", 0)) + 1,
        "seed": int(seed),
        "metrics": {
            **{key: value for key, value in metrics.items() if key != "fills"},
            "fold": int(fold.fold_index),
            "purged": int(fold.purged),
            "embargoed": int(fold.embargoed),
            "n_train_steps": int(train_window.n_steps),
            "n_validation_steps": int(validation_window.n_steps),
            "n_train": int(fold.n_train),
            "n_validation": int(fold.n_validation),
            "decision_steps_train": int(np.count_nonzero(train_window.decision_mask))
            if train_window.decision_mask is not None
            else int(train_window.n_steps),
            "decision_steps_validation": int(
                np.count_nonzero(validation_window.decision_mask)
            )
            if validation_window.decision_mask is not None
            else int(validation_window.n_steps),
            "feature_scaling": {
                "kind": scaler_stats["kind"],
                "fitted_on": scaler_stats["fitted_on"],
                "n_train": int(scaler_stats["n_train"]),
                "active_features": [name for name,keep in zip(panel.feature_ids,scaler_stats["keep"],strict=True) if keep],
            },
            "curriculum": adapter.diagnostics.get("curriculum"),
            "training_device": adapter.diagnostics.get("device"),
            "training_log": list(adapter.diagnostics.get("training_log", []) or []),
        },
        "scaler": {
            "mean": [float(value) for value in scaler_stats["mean"]],
            "scale": [float(value) for value in scaler_stats["scale"]],
            "keep": scaler_stats["keep"].tolist(),
            "clip": scaler_stats["clip"],
            "fitted_on": scaler_stats["fitted_on"],
        },
        "benchmarks": benchmarks,
        "adapter": adapter,
    }


def aggregate(outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-configuration summary across **all** folds and seeds.

    The previous selection took ``max`` over fold×seed pairs, which is a lottery:
    one lucky seed became "the model" and the spread was never reported
    (audit R6). A configuration is now described by its mean, its worst fold and
    its worst seed, so a fragile result is visibly fragile.
    """
    if not outcomes:
        return {"fold_count": 0, "runs": 0, "positive_fold_fraction": None}
    keys = ("net_pnl_pct", "max_drawdown", "turnover", "trade_count")
    aggregated: dict[str, Any] = {
        "fold_count": len({item["fold"] for item in outcomes}),
        "runs": len(outcomes),
        "seeds": sorted({int(item.get("seed", 0)) for item in outcomes}),
    }
    for key in keys:
        values = [float(item["metrics"].get(key, 0.0)) for item in outcomes]
        aggregated[f"{key}_mean"] = round(float(np.mean(values)), 6)
        aggregated[f"{key}_std"] = round(float(np.std(values)), 6)
        aggregated[f"{key}_worst"] = round(
            float(min(values) if key != "max_drawdown" else min(values)), 6
        )
    aggregated["max_drawdown_worst"] = round(
        min(float(item["metrics"].get("max_drawdown", 0.0)) for item in outcomes), 6
    )
    nets = [float(item["metrics"].get("net_pnl_pct", 0.0)) for item in outcomes]
    aggregated["positive_fold_fraction"] = round(
        sum(1 for value in nets if value > 0) / len(nets), 6
    )
    aggregated["active_run_fraction"] = round(
        sum(int(item["metrics"].get("trade_count", 0) or 0) > 0 for item in outcomes) / len(outcomes), 6
    )
    aggregated["worst_run_net_pnl_pct"] = round(min(nets), 6)
    aggregated["best_run_net_pnl_pct"] = round(max(nets), 6)
    aggregated["folds"] = [
        {key: value for key, value in item.items() if key != "adapter"} for item in outcomes
    ]
    return aggregated


def selection_score(aggregated: dict[str, Any]) -> float:
    """Pre-declared ranking of one configuration, not of one lucky run.

    Median net return is not available with a handful of runs, so the score is
    the mean net return *minus* half the worst run's shortfall: a configuration
    that only works in its best fold cannot win on its best fold alone.
    """
    mean = float(aggregated.get("net_pnl_pct_mean", 0.0) or 0.0)
    worst = float(aggregated.get("worst_run_net_pnl_pct", 0.0) or 0.0)
    drawdown = abs(float(aggregated.get("max_drawdown_worst", 0.0) or 0.0))
    return mean + 0.5 * worst - 0.25 * drawdown


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _persist_experiment(
    *,
    experiment_id: str,
    job_id: str,
    config: RLConfig,
    status: str,
    dataset_hash: str,
    cv: dict[str, Any],
    test: dict[str, Any] | None,
    benchmarks: dict[str, Any],
    warnings: list[str],
) -> None:
    db = get_databases().models
    now = utc_now_iso()
    metrics = {
        "cv": cv,
        "test": test,
        "benchmarks": benchmarks,
        "warnings": warnings,
    }
    with db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO experiments(experiment_id, job_id, dataset, algorithm, status, config,
                                    preflight, metrics, equity, folds, cache_stats, error,
                                    created_at, started_at, finished_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(experiment_id) DO UPDATE SET
                status=excluded.status, metrics=excluded.metrics, folds=excluded.folds, equity=excluded.equity,
                finished_at=excluded.finished_at
            """,
            (
                experiment_id,
                job_id,
                config.dataset,
                config.algorithm,
                status,
                json.dumps(config.effective(), default=str),
                json.dumps({"dataset_hash": dataset_hash}, default=str),
                json.dumps(metrics, default=str),
                json.dumps((test or {}).get("equity", []), default=str),
                json.dumps(cv.get("folds", []), default=str),
                "{}",
                None,
                now,
                now,
                now if status in {"succeeded", "failed"} else None,
            ),
        )


def _persist_model(
    *,
    experiment_id: str,
    config: RLConfig,
    manifest: dict[str, Any],
    cv: dict[str, Any],
    test: dict[str, Any] | None,
    benchmarks: dict[str, Any],
) -> dict[str, Any]:
    db = get_databases().models
    now = utc_now_iso()
    identifier = new_model_id()
    name = f"{config.algorithm} · {config.preset} · {experiment_id[-6:]}"
    with db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO models(model_id, experiment_id, name, algorithm, dataset, status, metrics,
                               config, checkpoint, checkpoint_kind, created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                identifier,
                experiment_id,
                name,
                config.algorithm,
                config.dataset,
                "candidate",
                json.dumps(
                    {"cv": cv, "test": test, "benchmarks": benchmarks}, default=str
                ),
                json.dumps(config.effective(), default=str),
                json.dumps(manifest, default=str),
                "inference_artifact",
                now,
                now,
            ),
        )
    return {
        "model_id": identifier,
        "name": name,
        "algorithm": config.algorithm,
        "checkpoint_kind": "inference_artifact",
        "status": "candidate",
        "artifact": {
            "manifest": manifest,
            "checksum": manifest.get("checksum", ""),
            "path": manifest.get("path", ""),
        },
    }


# ---------------------------------------------------------------------------
# Job handler
# ---------------------------------------------------------------------------


def run_rl_training(ctx: JobContext) -> dict[str, Any]:
    """Job handler for kind ``rl_train``."""
    started = time.monotonic()
    from . import audit
    config = config_from_request(dict(getattr(ctx, "request", {}) or {}))
    audit.record("config",algorithm=config.algorithm,seed=config.seed,steps=config.total_timesteps,seeds=config.seeds)
    experiment_id = new_experiment_id()
    dataset_hash = ""
    spec = get_algorithm(config.algorithm)
    warnings: list[str] = list(spec.limitations) if spec else []
    try:
        ctx.progress(0.02, stage="dataset", message="Чтение набора данных")
        T._ensure_manifest_history(ctx, config.dataset)
        frame, dataset_hash, manifest_row = T.load_dataset_frame(config.dataset)
        config.interval_min = int(manifest_row.get("interval_min") or config.interval_min)

        ctx.progress(0.08, stage="features", message="Расчёт признаков")
        graph = (
            G.FeatureGraph.from_dict(config.graph)
            if config.graph
            else G.preset_graph(config.preset if config.preset in F.PRESETS else "technical")
        )
        validation = G.assert_graph_ok(graph)
        if not config.feature_ids:
            config.feature_ids = list(validation.feature_ids)
        panel = T.build_panel(
            frame,
            feature_ids=config.feature_ids,
            horizon_bars=config.horizon_bars,
            graph=graph,
            dataset_hash=dataset_hash,
            interval_min=config.interval_min,
            lots_by_instrument=T._manifest_lots(manifest_row),
            policy_observations_only=True,
        )
        audit.record("dataset",dataset_hash=dataset_hash,features=panel.feature_ids,instruments=panel.instrument_ids,steps=len(panel.steps))
        features, volumes = dense_arrays(panel)
        ctx.check_cancelled()

        ctx.progress(0.14, stage="folds", message="Построение фолдов")
        purge = PurgeRule.from_minutes(max(1, config.horizon_bars * config.interval_min))
        fold_set = S.make_folds(
            panel.frame.select(["ts", "instrument_id", "label_available_at"]),
            n_folds=config.n_folds,
            purge=purge,
            test_fraction=config.test_fraction,
        )
        for fold in fold_set.folds:
            S.assert_no_leakage(fold, purge=purge)
            S.assert_indices_disjoint(fold)

        outcomes: list[dict[str, Any]] = []
        total_runs = max(1, len(fold_set.folds) * config.seeds)
        done = 0
        for fold in fold_set.folds:
            for seed_offset in range(config.seeds):
                ctx.check_cancelled()
                seed = config.seed + seed_offset
                ctx.progress(
                    0.14 + 0.6 * (done / total_runs),
                    stage=f"fold:{fold.fold_index}",
                    message=(
                        f"{config.algorithm}: фолд {fold.fold_index}, seed {seed}"
                    ),
                )
                audit.record("fold_start",algorithm=config.algorithm,fold=fold.fold_index,seed=seed)
                audit.message(f"Запуск {done + 1} из {total_runs} · отрезок {fold.fold_index + 1} · seed {seed}")
                outcomes.append(
                    run_rl_fold(
                        config,
                        panel=panel,
                        features=features,
                        volumes=volumes,
                        fold=fold,
                        seed=seed,
                    )
                )
                audit.summary("fold",outcomes[-1]["metrics"],algorithm=config.algorithm,fold=fold.fold_index,seed=seed)
                done += 1
        cv = aggregate(outcomes)
        # Selection happens on **seed aggregates**, never on a single fold×seed
        # pair: the previous ``max(...)`` picked the luckiest run and presented it
        # as "the model", which is how a fragile policy became a candidate
        # (audit R6). Every seed is scored by its own mean across folds, and the
        # winner is the one that survives the pre-declared rule.
        by_seed: dict[int, list[dict[str, Any]]] = {}
        for item in outcomes:
            by_seed.setdefault(int(item.get("seed", 0)), []).append(item)
        seed_scores: dict[int, float] = {}
        seed_aggregates: dict[int, dict[str, Any]] = {}
        for seed_value, items in by_seed.items():
            aggregate_for_seed = aggregate(items)
            seed_aggregates[seed_value] = aggregate_for_seed
            seed_scores[seed_value] = selection_score(aggregate_for_seed)
        # Prefer a seed that actually produced fills consistently in active
        # research. Preserve economic ranking within the activity tier.
        winning_seed = max(seed_scores, key=lambda value: (
            seed_aggregates[value]["active_run_fraction"] if config.active_research and config.algorithm == "PPO" else 0,
            seed_scores[value],
        ))
        seed_runs = by_seed[winning_seed]
        # Within the winning seed the representative run is its *median* fold, so
        # the artifact is not the best-looking fold of an already chosen seed.
        active_runs = [item for item in seed_runs if item["metrics"].get("trade_count", 0) > 0]
        if config.active_research and config.algorithm == "PPO":
            if active_runs:
                seed_runs = active_runs
            else:
                warnings.append("На валидации выбранного запуска нет исполнений: торговая политика не найдена.")
        ordered = sorted(
            seed_runs, key=lambda item: float(item["metrics"].get("net_pnl_pct", 0.0))
        )
        best = ordered[len(ordered) // 2]
        cv["selection"] = {
            "rule": "activity_then_mean_across_folds" if config.active_research and config.algorithm == "PPO" else "mean_across_folds_then_seed",
            "seeds": {str(key): round(value, 6) for key, value in seed_scores.items()},
            "winning_seed": int(winning_seed),
            "representative_fold": int(best["fold"]),
            "seed_aggregates": {
                str(key): {
                    "active_run_fraction": value.get("active_run_fraction"),
                    "net_pnl_pct_mean": value.get("net_pnl_pct_mean"),
                    "worst_run_net_pnl_pct": value.get("worst_run_net_pnl_pct"),
                    "positive_fold_fraction": value.get("positive_fold_fraction"),
                    "max_drawdown_worst": value.get("max_drawdown_worst"),
                }
                for key, value in seed_aggregates.items()
            },
        }

        ctx.progress(0.84, stage="test", message="Оценка отложенной выборки (один раз)")
        # Selection happened on validation; the test tail is now evaluated once
        # with the already-chosen policy. No re-tuning follows this point.
        test_steps = steps_of(panel, np.asarray(fold_set.test_indices))
        # A policy and its input transform form a single artifact.
        scaled_all = apply_policy_scaler(panel, features, best["scaler"])
        test_window = window_of(panel, scaled_all, volumes, test_steps)

        test_rules = TradingRules(
            rebalance_bars=int(config.rebalance_bars),
            min_hold_bars=int(config.min_hold_bars),
            min_weight_band=float(config.min_weight_band),
            turnover_daily_cap=float(config.turnover_daily_cap),
        )
        test_env = _env(test_window, env_config(config, panel), test_rules)
        audit.record("test_start",algorithm=config.algorithm,seed=winning_seed,representative_fold=best["fold"],bar_times=panel.steps[test_window.start:test_window.end+1])
        test_metrics = rl.evaluate_policy(best["adapter"], test_env, seed=winning_seed)
        audit.summary("test",test_metrics,algorithm=config.algorithm,seed=winning_seed)
        if not test_metrics.get("trade_count"):
            warnings.append("На контрольном периоде нет исполнений. Нулевой результат не подтверждает торговую способность.")
        elif float(test_metrics.get("net_pnl_pct", 0)) <= 0:
            warnings.append("Контрольный результат после расходов не положителен; прибыльность не подтверждена.")
        if cv.get("active_run_fraction", 1) < 1:
            warnings.append("Часть проверок не совершила сделок; политика нестабильна.")
        test_metrics["curriculum"] = best["adapter"].diagnostics.get("curriculum")
        test_payload = {
            "available": True,
            "equity": T._equity_view(
                [{"step": 0, "equity": float(config.initial_cash), "exposure": 0.0}]
                + [dict(row, step=i) for i, row in enumerate(test_env.equity_curve(), 1)],
                first_step=0,
            ),
            "metrics": {key: value for key, value in test_metrics.items() if key != "fills"},
            "benchmarks": _benchmarks(
                test_window,
                config=config,
                decision_steps=test_steps,
                rules=test_rules,
            ),
            "note": "отложенная выборка оценена один раз после выбора конфигурации",
        }
        # The same trading report the supervised path produces, built from the
        # policy's own fill log: the lab screen renders one shape for both.
        from .report import build_trading_report

        report = build_trading_report(
            metrics=test_metrics,
            equity=test_env.equity_curve(),
            fills=test_env.history(),
            skipped=test_env.skipped_events(),
            # ``steps`` must be indexed by the same absolute step number the fills
            # carry (``executed_at``). Passing the window-local range made every
            # fill land on a distinct "day" — a real run reported «1 648 дней со
            # сделками» on a 148-day window.
            steps=list(panel.steps[test_window.start:test_window.end + 1]),
            instrument_labels=_window_labels(panel, test_window),
            extra={
                "decisions": test_metrics.get("decisions"),
                "trading_rules": test_metrics.get("trading_rules"),
                "drawdown_penalty": test_metrics.get("drawdown_penalty"),
                "evaluations": best["adapter"].diagnostics.get("evaluations"),
                "best_checkpoint_restored": best["adapter"].diagnostics.get(
                    "best_checkpoint_restored"
                ),
            },
        ).to_dict()
        test_payload["report"] = report


        ctx.progress(0.92, stage="artifact", message="Сохранение артефакта политики")
        manifest = rl.save_policy_artifact(
            best["adapter"],
            config=env_config(config, panel),
            feature_ids=panel.feature_ids,
            dataset_hash=dataset_hash,
            experiment_id=experiment_id,
        )
        manifest["scaler"] = best["scaler"]
        manifest["representative_fold"] = int(best["fold"])
        manifest["training_seed"] = int(winning_seed)
        load_check = rl.load_policy_artifact(manifest)
        manifest["load_check"] = {
            "loaded": load_check["loaded"],
            "action": load_check["action"][:8],
        }
        _persist_experiment(
            experiment_id=experiment_id,
            job_id=str(getattr(ctx, "job_id", "") or ""),
            config=config,
            status="succeeded",
            dataset_hash=dataset_hash,
            cv=cv,
            test=test_payload,
            benchmarks=test_payload["benchmarks"],
            warnings=warnings,        )
        model = _persist_model(
            experiment_id=experiment_id,
            config=config,
            manifest=manifest,
            cv=cv,
            test=test_payload,
            benchmarks=test_payload["benchmarks"],
        )
        ctx.progress(1.0, stage="done", message="Готово")
        return {
            "experiment_id": experiment_id,
            "dataset": config.dataset,
            "dataset_hash": dataset_hash,
            "algorithm": config.algorithm,
            "effective_config": config.effective(),
            "cv": cv,
            "test": test_payload,
            "models": [model],
            "artifact": manifest,
            "duration_seconds": round(time.monotonic() - started, 3),
            "warnings": warnings,
            "metrics_note": (
                "cv — walk-forward по фолдам для каждого seed; test — отложенная выборка, "
                "оценённая один раз; бенчмарки — на том же окне и движке исполнения"
            ),
        }
    except TraiderError as exc:
        _persist_experiment(
            experiment_id=experiment_id,
            job_id=str(getattr(ctx, "job_id", "") or ""),
            config=config,
            status="failed",
            dataset_hash=dataset_hash,
            cv={},
            test=None,
            benchmarks={},
            warnings=[*warnings, exc.message],
        )
        raise
    except JobCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - handler reports, never leaks
        _persist_experiment(
            experiment_id=experiment_id,
            job_id=str(getattr(ctx, "job_id", "") or ""),
            config=config,
            status="failed",
            dataset_hash=dataset_hash,
            cv={},
            test=None,
            benchmarks={},
            warnings=[*warnings, str(exc)],
        )
        raise TraiderError(
            "Обучение RL прервано внутренней ошибкой",
            code="rl_training_failed",
            details={"error": str(exc)},
        ) from exc


def register() -> None:
    """Register the ``rl_train`` handler (idempotent)."""
    register_handler("rl_train", run_rl_training)


__all__ = [
    "RL_TRAINER_IMPL_VERSION",
    "DenseWindow",
    "RLConfig",
    "aggregate",
    "config_from_request",
    "dense_arrays",
    "env_config",
    "register",
    "run_rl_fold",
    "run_rl_training",
    "window_of",
]
