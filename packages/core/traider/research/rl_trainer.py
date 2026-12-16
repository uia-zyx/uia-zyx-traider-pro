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
from ..jobs import JobContext, register_handler
from ..timeutil import utc_now_iso
from . import backtest as BT
from . import features as F
from . import fees as FEES
from . import graph as G
from . import rl
from . import splits as S
from . import trainer as T
from .fees import DEFAULT_COMMISSION_BPS, DEFAULT_SLIPPAGE_BPS
from .registry import get_algorithm

RL_TRAINER_IMPL_VERSION = "1"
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
    total_timesteps: int = 4000
    commission_bps: float = 5.0
    slippage_bps: float = 2.0
    max_participation: float = 0.10
    initial_cash: str = "1000000"
    max_position_weight: float = 0.20
    max_gross_exposure: float = 0.85
    max_positions: int = 10
    graph: dict[str, Any] | None = None
    params: dict[str, Any] = field(default_factory=dict)
    fee_profile: FEES.FeeProfile | None = None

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
            },
            "rl": {
                "total_timesteps": self.total_timesteps,
                "seeds": self.seeds,
                "seed": self.seed,
                "params": dict(self.params),
            },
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
    total = int(payload.get("total_timesteps") or merged_params.get("total_timesteps") or 4000)
    # An explicit 0 bps is a value: "or 5.0" turned a free diagnostic run into a
    # charged one. Only an absent field falls back to the default.
    fee_profile = FEES.profile_from_payload(
        payload,
        default_commission_bps=DEFAULT_COMMISSION_BPS,
        default_slippage_bps=DEFAULT_SLIPPAGE_BPS,
    )
    return RLConfig(
        dataset=dataset,
        algorithm=algorithm,
        preset=preset,
        feature_ids=feature_ids,
        n_folds=max(1, int(payload.get("n_folds") or 3)),
        horizon_bars=max(1, int(payload.get("horizon_bars") or 3)),
        interval_min=max(1, int(payload.get("interval_min") or 5)),
        test_fraction=float(payload.get("test_fraction") or 0.2),
        seed=int(payload.get("seed") or 42),
        seeds=max(1, min(MAX_RL_SEEDS, int(payload.get("seeds") or 1))),
        total_timesteps=max(256, total),
        commission_bps=float(fee_profile.buy_bps),
        slippage_bps=float(fee_profile.slippage_buy_bps),
        max_participation=_number(payload, "max_participation", 0.10),
        initial_cash=str(payload.get("initial_cash") or "1000000"),
        max_position_weight=_number(payload, "max_position_weight", 0.20),
        max_gross_exposure=_number(payload, "max_gross_exposure", 0.85),
        max_positions=max(1, int(payload.get("max_positions") or 10)),
        graph=graph_payload,
        params=merged_params,
        fee_profile=fee_profile,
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

    @property
    def n_steps(self) -> int:
        return int(self.end - self.start + 1)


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
    """Slice the dense arrays to the contiguous step range covering ``steps``."""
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
    return DenseWindow(
        features=features[start : end + 1],
        prices=panel.prices[start : end + 1],
        available=panel.available[start : end + 1],
        tradable=panel.tradable[start : end + 1],
        volumes=None if volumes is None else volumes[start : end + 1],
        start=start,
        end=end,
    )


def env_config(config: RLConfig, panel: T.Panel) -> rl.EnvConfig:
    profile = config.fee_profile or FEES.symmetric_profile(
        commission_bps=config.commission_bps, slippage_bps=config.slippage_bps
    )
    return rl.EnvConfig(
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


def _env(window: DenseWindow, config: rl.EnvConfig) -> rl.PortfolioEnv:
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
    )


def _benchmarks(
    window: DenseWindow,
    *,
    config: RLConfig,
    decision_steps: np.ndarray,
) -> dict[str, Any]:
    """Cash / equal / momentum on the same window and the same engine."""
    mask = np.zeros(window.n_steps, dtype=bool)
    for step in decision_steps:
        position = int(step) - window.start
        if 0 <= position < window.n_steps:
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
    for kind in ("cash", "equal", "momentum"):
        scores = None
        if kind == "momentum":
            scores = _momentum_scores(window.prices, lookback=20)
        weights = BT.benchmark_weights(
            n_steps, n_instruments, kind=kind, scores=scores, top_k=config.max_positions
        )
        outcome = BT.simulate_portfolio(
            {},
            weights,
            prices=window.prices,
            available=window.available,
            decision_mask=mask,
            instrument_ids=[f"asset_{index}" for index in range(n_instruments)],
            lots=[1] * n_instruments,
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
    train_window = window_of(panel, features, volumes, train_steps)
    validation_window = window_of(panel, features, volumes, validation_steps)
    env_cfg = env_config(config, panel)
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
    )
    benchmarks = _benchmarks(
        validation_window,
        config=config,
        decision_steps=validation_steps,
    )
    return {
        "fold": int(fold.fold_index),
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
        },
        "benchmarks": benchmarks,
        "adapter": adapter,
    }


def aggregate(outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    if not outcomes:
        return {"fold_count": 0}
    keys = ("net_pnl_pct", "max_drawdown", "turnover", "trade_count")
    aggregated: dict[str, Any] = {
        "fold_count": len({item["fold"] for item in outcomes}),
        "runs": len(outcomes),
    }
    for key in keys:
        values = [float(item["metrics"].get(key, 0.0)) for item in outcomes]
        aggregated[f"{key}_mean"] = round(float(np.mean(values)), 6)
        aggregated[f"{key}_std"] = round(float(np.std(values)), 6)
    aggregated["max_drawdown_worst"] = round(
        min(float(item["metrics"].get("max_drawdown", 0.0)) for item in outcomes), 6
    )
    aggregated["folds"] = [
        {key: value for key, value in item.items() if key != "adapter"} for item in outcomes
    ]
    return aggregated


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
                status=excluded.status, metrics=excluded.metrics, folds=excluded.folds,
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
                json.dumps(cv.get("equity", []), default=str),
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
    config = config_from_request(dict(getattr(ctx, "request", {}) or {}))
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
            lots_by_instrument=T._manifest_lots(manifest_row),
        )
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
                done += 1
        cv = aggregate(outcomes)
        best = max(outcomes, key=lambda item: float(item["metrics"].get("net_pnl_pct", 0.0)))

        ctx.progress(0.84, stage="test", message="Оценка отложенной выборки (один раз)")
        # Selection happened on validation; the test tail is now evaluated once
        # with the already-chosen policy. No re-tuning follows this point.
        test_steps = steps_of(panel, np.asarray(fold_set.test_indices))
        test_window = window_of(panel, features, volumes, test_steps)
        test_env = _env(test_window, env_config(config, panel))
        test_metrics = rl.evaluate_policy(best["adapter"], test_env, seed=config.seed)
        test_payload = {
            "available": True,
            "metrics": {key: value for key, value in test_metrics.items() if key != "fills"},
            "benchmarks": _benchmarks(
                test_window,
                config=config,
                decision_steps=test_steps,
            ),
            "note": "отложенная выборка оценена один раз после выбора конфигурации",
        }

        ctx.progress(0.92, stage="artifact", message="Сохранение артефакта политики")
        manifest = rl.save_policy_artifact(
            best["adapter"],
            config=env_config(config, panel),
            feature_ids=config.feature_ids,
            dataset_hash=dataset_hash,
            experiment_id=experiment_id,
        )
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
            benchmarks=cv.get("folds", [{}])[0].get("benchmarks", {}) if outcomes else {},
            warnings=warnings,
        )
        model = _persist_model(
            experiment_id=experiment_id,
            config=config,
            manifest=manifest,
            cv=cv,
            test=test_payload,
            benchmarks={},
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
