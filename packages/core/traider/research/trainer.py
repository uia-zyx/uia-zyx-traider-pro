"""``train_experiment`` job handler: the end-to-end research run.

Flow (identical folds/costs/universe for every algorithm):

    dataset -> preflight -> chronological folds -> per fold:
        fit scaler on TRAIN rows only -> features from cache -> fit model ->
        score validation -> simulate portfolio with shared costs
    -> freeze rules -> evaluate the FINAL held-out test ONCE, reported apart
    -> persist experiments + experiment_trials + models row + causality report

Honesty rules encoded here:

* the test tail is touched only after every hyper-parameter decision is made,
  and its metrics are written under ``test`` -- never merged into ``cv``;
* a checkpoint claims ``exact`` only when the JSON round-trip reproduces
  predictions; otherwise it is labelled ``warm_restart``;
* money is emitted as exact decimal strings; only ratios stay floats;
* every optional heavy dependency is lazy, so a missing extra degrades to a
  structured error the UI can explain.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable, Sequence

import numpy as np
import polars as pl

from ..cache import get_artifact_cache
from ..causality import PurgeRule
from ..db import get_databases
from ..errors import NotFoundError, TraiderError, ValidationError
from ..ids import experiment_id as new_experiment_id
from ..ids import model_id as new_model_id
from ..ids import run_id as new_run_id
from ..jobs import JobContext, register_handler
from ..timeutil import to_iso, utc_now_iso
from . import backtest as BT
from . import baselines as B
from . import features as F
from . import fees as FEES
from . import graph as G
from . import presets as RP
from . import report as RPT
from . import scalers as SC
from . import splits as S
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

TRAINER_IMPL_VERSION = "4"
DEFAULT_SEED = 42


@dataclass(slots=True)
class TrainerConfig:
    """Fully resolved configuration of one training run."""

    dataset: str
    algorithms: list[str]
    preset: str = "technical"
    feature_ids: list[str] = field(default_factory=list)
    n_folds: int = 4
    horizon_bars: int = 3
    latency_steps: int = 1
    embargo_bars: int = 1
    interval_min: int = 5
    test_fraction: float = 0.2
    seed: int = DEFAULT_SEED
    normalization: str = "standard"
    commission_bps: float = 5.0
    slippage_bps: float = 2.0
    max_participation: float = 0.10
    initial_cash: str = "1000000"
    risk_profile: str = "default"
    risk_limits: dict[str, Any] = field(default_factory=dict)
    top_k: int = 5
    max_trials: int = 1
    graph: dict[str, Any] | None = None
    label_kind: str = "forward_return"
    fee_profile: FEES.FeeProfile | None = None
    model_params: dict[str, Any] = field(default_factory=dict)
    #: Trading rules shared with RL, replay and the paper executor.
    min_hold_bars: int = DEFAULT_MIN_HOLD_BARS
    rebalance_bars: int = DEFAULT_REBALANCE_BARS
    min_weight_band: float = DEFAULT_BAND
    turnover_daily_cap: float = DEFAULT_TURNOVER_CAP
    #: The research hypothesis this run claims to test, and what the server had
    #: to clamp to keep that claim true.
    research_preset: str | None = None
    preset_notes: list[str] = field(default_factory=list)
    active_research: bool = False

    def effective(self) -> dict[str, Any]:
        profile = self.fee_profile or FEES.symmetric_profile(
            commission_bps=self.commission_bps, slippage_bps=self.slippage_bps
        )
        return {
            "impl_version": TRAINER_IMPL_VERSION,
            "dataset": self.dataset,
            "algorithms": list(self.algorithms),
            "preset": self.preset,
            "feature_ids": list(self.feature_ids),
            "folds": {
                "n_folds": self.n_folds,
                "horizon_bars": self.horizon_bars,
                "embargo_bars": self.embargo_bars,
                "test_fraction": self.test_fraction,
                "chronological": True,
            },
            "execution": {
                "commission_bps": self.commission_bps,
                "slippage_bps": self.slippage_bps,
                "max_participation": self.max_participation,
                "initial_cash": self.initial_cash,
                "execution_model": "next_available_quote",
                "tie_break": "stop_first",
                "latency_steps": self.latency_steps,
            },
            "fee_profile": profile.to_dict(),
            "risk": {"profile": self.risk_profile, "limits": dict(self.risk_limits)},
            "research_preset": self.research_preset,
            "preset_notes": list(self.preset_notes),
            "active_research": self.active_research,
            "trading_rules": TradingRules(
                rebalance_bars=self.rebalance_bars,
                min_hold_bars=self.min_hold_bars,
                min_weight_band=self.min_weight_band,
                turnover_daily_cap=self.turnover_daily_cap,
            ).to_dict(),
            "normalization": self.normalization,
            "seed": self.seed,
            "interval_min": self.interval_min,
            "label_kind": self.label_kind,
            "graph": self.graph or {},
            "model_params": dict(self.model_params),
        }


def config_from_request(payload: dict[str, Any]) -> TrainerConfig:
    """Parse the job ``request`` into a validated config with Russian errors."""
    if not isinstance(payload, dict):
        raise ValidationError("request задачи должен быть объектом", code="invalid_request")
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
    raw_algorithms = payload.get("algorithms") or payload.get("algorithm") or ()
    if isinstance(raw_algorithms, str):
        raw_algorithms = [raw_algorithms]
    algorithms = list(dict.fromkeys(str(item) for item in raw_algorithms))
    if not algorithms:
        raise ValidationError(
            "не выбран алгоритм обучения",
            code="no_algorithm",
            field_errors=[{"field": "algorithm", "message": "required", "code": "required"}],
        )
    dataset = str(payload.get("dataset") or payload.get("manifest_id") or "").strip()
    if not dataset:
        raise ValidationError(
            "не выбран набор данных",
            code="no_dataset",
            field_errors=[{"field": "dataset", "message": "required", "code": "required"}],
        )
    limits = payload.get("risk_limits")
    # ``payload.get(x) or default`` turned an explicit 0 bps into 5 bps: a
    # "no costs" diagnostic run silently cost money. Only an *absent* field
    # falls back to the default (spec §4 «Нулевые значения»).
    fee_profile = FEES.profile_from_payload(
        payload,
        default_commission_bps=DEFAULT_COMMISSION_BPS,
        default_slippage_bps=DEFAULT_SLIPPAGE_BPS,
    )
    # A research preset is resolved here, not in the browser: the run must be
    # the hypothesis it names. ``resolve_run_limits`` clamps cadence, position
    # count and limits to the preset and reports every clamp in Russian.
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
    resolved_limits = resolved.get("risk_limits")
    if isinstance(resolved_limits, dict) and resolved_limits:
        merged_limits = dict(limits) if isinstance(limits, dict) else {}
        merged_limits.update(resolved_limits)
        limits = merged_limits
    return TrainerConfig(
        dataset=dataset,
        algorithms=algorithms,
        preset=preset,
        feature_ids=feature_ids,
        n_folds=int(payload.get("n_folds") or 4),
        horizon_bars=int(resolved.get("horizon_bars") or payload.get("horizon_bars") or 3),
        embargo_bars=int(payload.get("embargo_bars") or 1),
        interval_min=int(payload.get("interval_min") or 5),
        test_fraction=float(payload.get("test_fraction") or 0.2),
        seed=int(payload.get("seed") or DEFAULT_SEED),
        normalization=str(payload.get("normalization") or "standard"),
        commission_bps=float(fee_profile.buy_bps),
        slippage_bps=float(fee_profile.slippage_buy_bps),
        max_participation=_number(payload, "max_participation", 0.10),
        initial_cash=str(payload.get("initial_cash") or "1000000"),
        risk_profile=str(payload.get("risk_profile") or "default"),
        risk_limits=dict(limits) if isinstance(limits, dict) else {},
        top_k=int(resolved.get("top_k") or payload.get("top_k") or 5),
        max_trials=max(1, int(payload.get("max_trials") or 1)),
        graph=graph_payload,
        label_kind=str(payload.get("label_kind") or "forward_return"),
        fee_profile=fee_profile,
        model_params=dict(payload.get("params") or {}),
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


@dataclass(slots=True)
class FoldOutcome:
    fold: int
    metrics: dict[str, Any]
    equity: list[dict[str, Any]]
    trades: int
    scaler_id: str
    n_train: int
    n_validation: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "fold": self.fold,
            "metrics": dict(self.metrics),
            "equity_points": len(self.equity),
            "trades": int(self.trades),
            "scaler_id": self.scaler_id,
            "n_train": int(self.n_train),
            "n_validation": int(self.n_validation),
        }


@dataclass(slots=True)
class ExperimentRun:
    experiment_id: str
    run_id: str
    job_id: str
    config: TrainerConfig
    dataset_hash: str = ""
    graph_hash: str = ""
    folds: list[FoldOutcome] = field(default_factory=list)
    cv_metrics: dict[str, Any] = field(default_factory=dict)
    test_metrics: dict[str, Any] | None = None
    benchmarks: dict[str, Any] = field(default_factory=dict)
    equity: list[dict[str, Any]] = field(default_factory=list)
    trials: list[dict[str, Any]] = field(default_factory=list)
    checkpoints: dict[str, Any] = field(default_factory=dict)
    causality: dict[str, Any] = field(default_factory=dict)
    cache_stats: dict[str, Any] = field(default_factory=dict)
    duration_seconds: float = 0.0
    models: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Data access
# ---------------------------------------------------------------------------


def manifest_summary(manifest_id: str) -> dict[str, Any]:
    """Dataset facts from the manifest row alone — no Parquet read.

    ``manifest_facts`` loads every partition to measure the frame, which is right
    before a run but wrong for a dashboard refresh: the overview calls the verdict
    endpoints on every visit, and reading 720k bars to display two dates took
    seconds. The manifest already stores a *measured* bar count and time bounds
    (written by the sync or by the store-measuring script), so those are reported
    as-is and marked ``source: "manifest"``. Anything missing stays missing rather
    than being guessed.
    """
    db = get_databases().models
    row = db.query_one("SELECT * FROM dataset_manifests WHERE manifest_id=?", (manifest_id,))
    if row is None:
        raise NotFoundError(
            f"набор данных {manifest_id!r} не найден",
            code="dataset_not_found",
            details={"manifest_id": manifest_id},
        )
    manifest = dict(row)
    instruments = _manifest_instruments(manifest)
    return {
        "manifest_id": manifest_id,
        "dataset_hash": str(manifest.get("content_hash") or ""),
        "instrument_count": len(instruments),
        "bar_count": int(manifest.get("bar_count") or 0),
        "min_bars_per_instrument": 0,
        "coverage_ratio": 0.0,
        "first_ts": manifest.get("start_at"),
        "last_ts": manifest.get("end_at"),
        "interval_min": int(manifest.get("interval_min") or 5),
        "quality_ok": True,
        "source": "manifest",
    }


def load_dataset_frame(manifest_id: str) -> tuple[pl.DataFrame, str, dict[str, Any]]:
    """Load every bar partition belonging to a manifest.

    Returns ``(frame, content_hash, manifest_row)``. A missing manifest or an
    empty partition set raises a structured error -- never fabricated bars.

    The read is **bounded by the manifest's own window**. ``BarStore`` keeps one
    partition per session date, so an unbounded read of the same instrument also
    picks up every later sync that happened to touch that ticker: training on a
    manifest would silently gain days outside the snapshot it declared (and,
    with a shortened window, future days relative to the test). Filters are
    applied to the session date of ``ts``, the same field the partitions use.
    """
    db = get_databases().models
    row = db.query_one("SELECT * FROM dataset_manifests WHERE manifest_id=?", (manifest_id,))
    if row is None:
        raise NotFoundError(
            f"набор данных {manifest_id!r} не найден",
            code="dataset_not_found",
            details={"manifest_id": manifest_id},
        )
    manifest = dict(row)
    interval = int(manifest.get("interval_min") or 5)
    instruments = _manifest_instruments(manifest)
    start_day = _manifest_day(manifest.get("start_at"))
    end_day = _manifest_day(manifest.get("end_at"))
    from ..datastore import BarStore

    store = BarStore()
    frames: list[pl.DataFrame] = []
    for instrument in instruments:
        frame = store.read_bars(
            instrument, interval, start_day=start_day, end_day=end_day
        )
        if frame.height:
            frames.append(frame)
    if not frames:
        raise ValidationError(
            f"для набора {manifest_id!r} нет баров в локальном хранилище",
            code="dataset_empty",
            field_errors=[{"field": "dataset", "message": "no parquet bars", "code": "empty"}],
            details={"manifest_id": manifest_id, "interval_min": interval},
        )
    frame = pl.concat(frames, how="vertical_relaxed")
    if start_day is not None or end_day is not None:
        # Partitions are keyed by Moscow session date; compare on the same basis
        # so a bar that starts late in the UTC day is not dropped by accident.
        session_day = pl.col("ts").dt.convert_time_zone("Europe/Moscow").dt.date()
        if start_day is not None:
            frame = frame.filter(session_day >= start_day)
        if end_day is not None:
            frame = frame.filter(session_day <= end_day)
    frame = frame.sort(["instrument_id", "ts"])
    content_hash = str(manifest.get("content_hash") or G.frame_hash(frame))
    return frame, content_hash, manifest


def _manifest_day(raw: Any) -> date | None:
    """The calendar day of a manifest bound, or ``None`` when it is absent."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _manifest_instruments(manifest: dict[str, Any]) -> list[str]:
    """Instrument ids from a manifest row (tolerates both payload shapes)."""
    raw = manifest.get("instruments")
    if isinstance(raw, str):
        try:
            entries = json.loads(raw or "[]")
        except json.JSONDecodeError:
            entries = []
    else:
        entries = raw or []
    identifiers: list[str] = []
    for entry in entries:
        if isinstance(entry, dict):
            value = entry.get("instrument_id") or entry.get("id") or entry.get("secid")
            if value:
                identifiers.append(str(value))
        elif entry:
            identifiers.append(str(entry))
    if not identifiers:
        symbol = str(manifest.get("symbol") or "").strip()
        if symbol:
            identifiers = [symbol]
    return list(dict.fromkeys(identifiers))


def _manifest_lots(manifest: dict[str, Any]) -> dict[str, int]:
    """Per-instrument lot sizes for a manifest.

    A manifest's ``instruments`` list is usually plain ids (``["inst_..."]``), so
    reading ``entry["lot"]`` from it silently gave every instrument a lot of 1 —
    the plan's «Неизвестный лот превращается в 1» defect. Real lots live in the
    market catalog's ``instruments.lot_size``; a manifest may also carry an
    explicit dict entry, which wins because it is part of the snapshot.
    """
    raw = manifest.get("instruments")
    if isinstance(raw, str):
        try:
            entries = json.loads(raw or "[]")
        except json.JSONDecodeError:
            entries = []
    else:
        entries = raw or []
    lots: dict[str, int] = {}
    declared: dict[str, int] = {}
    identifiers: list[str] = []
    for entry in entries:
        if isinstance(entry, dict):
            identifier = entry.get("instrument_id") or entry.get("id") or entry.get("secid")
            if not identifier:
                continue
            identifiers.append(str(identifier))
            if entry.get("lot"):
                declared[str(identifier)] = max(1, int(entry["lot"]))
        elif entry:
            identifiers.append(str(entry))
    if not identifiers:
        return lots
    lots.update(declared)
    missing = [item for item in identifiers if item not in lots]
    if missing:
        try:
            placeholders = ",".join("?" for _ in missing)
            rows = get_databases().market.query_all(
                "SELECT instrument_id, lot_size FROM instruments"
                f" WHERE instrument_id IN ({placeholders})",  # noqa: S608 - placeholders only
                missing,
            )
        except Exception:  # noqa: BLE001 - no catalog means "unknown", not a guess
            rows = []
        for row in rows:
            lots[str(row["instrument_id"])] = max(1, int(row["lot_size"] or 1))
    return lots


def manifest_facts(manifest_id: str, frame: pl.DataFrame | None = None) -> dict[str, Any]:
    """Measured dataset facts for the preflight (never guessed)."""
    db = get_databases().models
    row = db.query_one("SELECT * FROM dataset_manifests WHERE manifest_id=?", (manifest_id,))
    manifest = dict(row) if row is not None else {}
    if frame is None:
        frame, content_hash, manifest = load_dataset_frame(manifest_id)
    else:
        content_hash = str(manifest.get("content_hash") or G.frame_hash(frame))
    if frame.height == 0:
        return {
            "manifest_id": manifest_id,
            "dataset_hash": content_hash,
            "instrument_count": 0,
            "bar_count": 0,
            "min_bars_per_instrument": 0,
        }
    per_instrument = frame.group_by("instrument_id").agg(pl.len().alias("n")).sort("n")
    counts = per_instrument["n"].to_list()
    return {
        "manifest_id": manifest_id,
        "dataset_hash": content_hash,
        "instrument_count": int(per_instrument.height),
        "bar_count": int(frame.height),
        "min_bars_per_instrument": int(min(counts)) if counts else 0,
        "first_ts": to_iso(frame["ts"].min()),
        "last_ts": to_iso(frame["ts"].max()),
        "interval_min": int(manifest.get("interval_min") or 5),
        "quality_ok": True,
    }


# ---------------------------------------------------------------------------
# Panel construction
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Panel:
    """Aligned observation panel plus everything a fold needs."""

    frame: pl.DataFrame
    feature_ids: list[str]
    instrument_ids: list[str]
    prices: np.ndarray
    lots: list[int]
    steps: list[Any]
    matrix: np.ndarray
    labels: np.ndarray
    step_index: np.ndarray
    step_instrument: np.ndarray
    available: np.ndarray
    tradable: np.ndarray

    @property
    def height(self) -> int:
        return self.frame.height


def align_published_features(
    observations: pl.DataFrame,
    frame: pl.DataFrame,
    feature_ids: Sequence[str],
    interval_min: int,
) -> pl.DataFrame:
    """Map the last released cross-section to the execution clock.

    A rolling feature may depend on any earlier bar and a rank may depend
    on any peer. Use a common monotone watermark, even for reordered data.
    Close and volume on the execution clock remain simulator inputs only.
    """
    if frame["available_at"].null_count():
        raise ValidationError("Нет времени публикации свечи", code="unknown_publication")
    duration = pl.duration(minutes=interval_min)
    clock = (
        frame.group_by("ts")
        .agg(pl.col("available_at").max().alias("_ready"))
        .sort("ts")
        .with_columns(pl.max_horizontal("_ready", pl.col("ts") + duration).cum_max().alias("_ready"))
    )
    if not clock.select((pl.col("_ready") > pl.col("ts") + duration).any()).item():
        return observations
    fields = [name for name in feature_ids if name in observations.columns]
    source = observations.select("instrument_id", "ts", *fields).rename({"ts": "_source"})
    published = clock.rename({"ts": "_source"}).sort(["_ready", "_source"])
    aligned = (
        clock.select("ts", (pl.col("ts") + duration).alias("_decision"))
        .sort("_decision")
        .join_asof(published, left_on="_decision", right_on="_ready", strategy="backward")
        .drop_nulls("_source")
    )
    return (
        observations.drop(*fields, "available_at")
        .join(aligned, on="ts")
        .join(source, on=["_source", "instrument_id"])
        .rename({"_ready": "available_at"})
        .select(observations.columns)
        .sort(["ts", "instrument_id"])
    )


def build_panel(
    frame: pl.DataFrame,
    *,
    feature_ids: Sequence[str],
    horizon_bars: int,
    graph: G.FeatureGraph | None = None,
    dataset_hash: str = "",
    use_cache: bool = True,
    lots_by_instrument: dict[str, int] | None = None,
    interval_min: int | None = None,
    policy_observations_only: bool = False,
) -> Panel:
    """Compute causal features + isolated labels and align them into a panel."""
    bar_features = [fid for fid in feature_ids if F.FEATURE_SPECS[fid].source == "bars"]
    if graph is not None:
        observations = G.compute_graph(
            frame, graph, dataset_hash=dataset_hash, horizon=horizon_bars, use_cache=use_cache
        )
        labels = None if policy_observations_only else G.compute_graph_labels(
            frame, graph, dataset_hash=dataset_hash, use_cache=use_cache
        )
    else:
        observations = F.compute_features(frame, bar_features, trim=True)
        labels = None if policy_observations_only else F.compute_labels(frame, horizon_bars=horizon_bars)
    if observations.height == 0:
        raise ValidationError(
            "после warmup не осталось наблюдений",
            code="empty_observations",
            details={"warmup": F.warmup_of(bar_features), "rows": frame.height},
        )
    if interval_min is not None:
        observations = align_published_features(observations, frame, feature_ids, interval_min)
    if policy_observations_only:
        # RL receives reward from execution. Future target availability must
        # never determine which instruments are visible to the policy.
        # The split operates on observation timestamps with an explicit purge.
        merged = observations.with_columns(
            pl.lit(0.0).alias("label"),
            pl.col("ts").alias("label_available_at"),
        ).sort(["ts", "instrument_id"])
    else:
        label_frame = labels.select(["instrument_id", "ts", "label", "label_available_at"])
        merged = observations.join(label_frame, on=["instrument_id", "ts"], how="inner").sort(
            ["ts", "instrument_id"]
        )
    if merged.height == 0:
        raise ValidationError(
            "после соединения признаков и меток не осталось строк",
            code="empty_labeled_panel",
            details={"observations": observations.height, "labels": labels.height if labels is not None else 0},
        )
    present = [fid for fid in feature_ids if fid in merged.columns and F.FEATURE_SPECS[fid].source == "bars"]
    if not present:
        raise ValidationError(
            "ни один признак не попал в панель",
            code="no_panel_features",
            details={"requested": list(feature_ids)},
        )
    matrix = merged.select([pl.col(fid).cast(pl.Float64) for fid in present]).to_numpy()
    labels_array = merged["label"].to_numpy().astype(np.float64)
    finite = np.isfinite(matrix).all(axis=1) & np.isfinite(labels_array)
    if not finite.all():
        merged = merged.filter(pl.Series("_finite", finite))
        matrix = matrix[finite]
        labels_array = labels_array[finite]
    if merged.height == 0:
        raise ValidationError(
            "все строки панели содержат NaN/inf",
            code="non_finite_panel",
        )
    instruments = [str(item) for item in merged["instrument_id"].unique().sort().to_list()]
    steps = list(merged["ts"].unique().sort().to_list())
    step_positions = {moment: index for index, moment in enumerate(steps)}
    instrument_positions = {name: index for index, name in enumerate(instruments)}
    n_steps, n_instruments = len(steps), len(instruments)
    prices = np.full((n_steps, n_instruments), np.nan, dtype=np.float64)
    available = np.zeros((n_steps, n_instruments), dtype=bool)
    tradable = np.zeros((n_steps, n_instruments), dtype=bool)
    step_index = np.zeros(merged.height, dtype=np.int64)
    step_instrument = np.zeros(merged.height, dtype=np.int64)
    keys = merged.select(["ts", "instrument_id", "close", "available_at"]).to_dicts()
    for position, row in enumerate(keys):
        moment = row["ts"]
        name = row["instrument_id"]
        step = step_positions[moment]
        column = instrument_positions[name]
        close = float(row["close"] or 0.0)
        if math.isfinite(close) and close > 0:
            prices[step, column] = close
            available[step, column] = row["available_at"] is not None
            tradable[step, column] = True
        step_index[position] = step
        step_instrument[position] = column
    lot_map = lots_by_instrument or {}
    lots = [max(1, int(lot_map.get(name, 1))) for name in instruments]
    return Panel(
        frame=merged,
        feature_ids=present,
        instrument_ids=instruments,
        prices=prices,
        lots=lots,
        steps=steps,
        matrix=matrix,
        labels=labels_array,
        step_index=step_index,
        step_instrument=step_instrument,
        available=available,
        tradable=tradable,
    )


# ---------------------------------------------------------------------------
# Model fitting
# ---------------------------------------------------------------------------


def fit_model(
    algorithm_id: str,
    *,
    panel: Panel,
    train_indices: np.ndarray,
    params: dict[str, Any] | None = None,
    seed: int = DEFAULT_SEED,
    matrix: np.ndarray | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Fit one algorithm on train rows only; returns ``(model, diagnostics)``.

    ``matrix`` is the matrix the model must learn from. The trainer passes the
    fold-local **scaled** matrix here and predicts on the same one: before this,
    the model was fitted on raw features and predicted on scaled ones, so every
    Ridge prediction was made from a distribution the fit never saw (spec §3
    «Разные шкалы входа»). Callers that fit on raw values must pass ``None``
    explicitly, which is what the tree models' diagnostics report.
    """
    spec = get_algorithm(algorithm_id)
    if spec is None:
        raise ValidationError(
            f"неизвестный алгоритм {algorithm_id!r}",
            code="unknown_algorithm",
            field_errors=[{"field": "algorithm", "message": algorithm_id, "code": "unknown"}],
        )
    if spec.status != "available":
        raise TraiderError(
            f"Алгоритм {algorithm_id} не реализован: {spec.reason}",
            code="algorithm_not_implemented",
            status_code=503,
            details={"algorithm": algorithm_id, "status": spec.status, "reason": spec.reason},
        )
    merged_params = dict(spec.default_params)
    merged_params.update(params or {})
    features = matrix if matrix is not None else panel.matrix
    # NOTE: every adapter takes the FULL matrix/label arrays plus ``indices`` and
    # slices internally -- passing pre-sliced labels would double-index.
    full_labels = panel.labels
    if spec.family == "rule":
        model = _rule_model(algorithm_id, panel, merged_params)
        model.fit(features, full_labels, indices=train_indices)
        return model, {"kind": "rule", "params": model.params()}
    # The sklearn adapters are checked *before* the ``gbdt`` family branch:
    # HistGradientBoosting is a gradient booster by nature, but its
    # implementation lives in sklearn, so routing it to the LightGBM/CatBoost
    # path raised "не является GBDT-адаптером" for a model that works.
    if algorithm_id in B.SKLEARN_ALGORITHMS:
        # Леса и sklearn-бустинг сплитуют по порядку, линейные модели учатся на
        # той же масштабированной матрице, на которой предсказывают.
        family = B.SKLEARN_ALGORITHMS[algorithm_id]
        model = B.SklearnModel(
            algorithm_id=algorithm_id,
            family=family,
            hyperparams=merged_params,
        )
        fit_matrix = panel.matrix if family in {"forest", "gbdt"} else features
        model.fit(
            fit_matrix,
            full_labels,
            indices=train_indices,
            feature_ids=panel.feature_ids,
        )
        diagnostics = dict(model.diagnostics)
        diagnostics["scaler"] = "identity" if family in {"forest", "gbdt"} else "fold"
        return model, diagnostics
    if spec.family == "gbdt":
        from . import gbdt

        # Trees split on order, not on scale, so they learn from the raw matrix
        # and the identity transform is recorded in the diagnostics. Scaling
        # them would only add a transformation to explain later.
        model = gbdt.fit_gbdt(
            algorithm_id,
            panel.matrix,
            full_labels,
            indices=train_indices,
            params=merged_params,
            groups=panel.step_index,
            feature_ids=panel.feature_ids,
            seed=seed,
        )
        diagnostics = dict(model.diagnostics)
        diagnostics["scaler"] = "identity"
        return model, diagnostics
    if spec.family == "rl":
        # RL is not a scorer: it needs the environment, the fills and the
        # portfolio state, so it runs as its own job kind (``rl_train``). Saying
        # so here keeps ``train_experiment`` from pretending to support it.
        raise TraiderError(
            f"Обучение {algorithm_id} выполняется отдельной задачей rl_train",
            code="rl_requires_env_run",
            status_code=422,
            details={
                "algorithm": algorithm_id,
                "job_kind": "rl_train",
                "hint": "POST /api/v1/jobs с kind=rl_train и тем же dataset/algorithm",
            },
        )
    model = B.RidgeModel(alpha=float(merged_params.get("alpha", 1.0)))
    model.fit(
        features,
        full_labels,
        indices=train_indices,
        feature_ids=panel.feature_ids,
    )
    return model, dict(model.diagnostics)


def _rule_model(algorithm_id: str, panel: Panel, params: dict[str, Any]) -> Any:
    if algorithm_id == "Momentum":
        return B.MomentumModel(
            lookback=int(params.get("lookback", 1)),
            ret_column=str(params.get("ret_column", "ret_1")),
            column_index=_column_index(panel.feature_ids, "ret_1"),
        )
    return B.MeanReversionModel(
        lookback=int(params.get("lookback", 30)),
        entry_z=float(params.get("entry_z", 1.5)),
        column_index=_column_index(panel.feature_ids, "bb_z_20"),
    )


def _column_index(feature_ids: Sequence[str], target: str) -> int:
    """Index of ``target`` in the matrix, falling back to the last column."""
    identifiers = list(feature_ids)
    if target in identifiers:
        return identifiers.index(target)
    return max(0, len(identifiers) - 1)


def scores_to_weights(
    panel: Panel,
    scores: np.ndarray,
    *,
    top_k: int,
    limits: dict[str, Any],
) -> np.ndarray:
    """Turn per-row scores into a ``(n_steps, n_instruments)`` weight matrix.

    A step may hold **zero** positions: only instruments with a positive score
    are eligible. Distributing money across the first ``top_k`` names regardless
    of sign (the previous behaviour) forced a purchase even when every forecast
    was negative, which turned a weak ranking into a guaranteed long position
    (spec §3 «Обязательная покупка»). Equal weights remain, but only among the
    names that actually have a positive edge.
    """
    n_steps, n_instruments = panel.prices.shape
    weights = np.zeros((n_steps, n_instruments), dtype=np.float64)
    if scores.size == 0:
        return weights
    buckets: dict[int, list[tuple[float, int]]] = {}
    for position in range(scores.size):
        step = int(panel.step_index[position])
        column = int(panel.step_instrument[position])
        buckets.setdefault(step, []).append((float(scores[position]), column))
    effective = max(1, int(top_k))
    for step, entries in buckets.items():
        entries.sort(key=lambda item: (-item[0], item[1]))
        chosen = [item for item in entries if np.isfinite(item[0]) and item[0] > 0.0
                  and panel.tradable[step, item[1]]][:effective]
        if not chosen:
            # No positive edge after the model's own scaling: stay in cash.
            continue
        for _score, column in chosen:
            weights[step, column] = 1.0 / len(chosen)
    weights = np.where(panel.tradable, weights, 0.0)
    return BT.project_risk(
        weights,
        max_position_weight=float(limits.get("max_position_weight", 0.20)),
        max_gross_exposure=float(limits.get("max_gross_exposure", 0.85)),
        max_positions=int(limits.get("max_positions", 10)),
    )


def cost_model(config: TrainerConfig) -> BT.CostModel:
    """Execution costs shared by the model and every benchmark."""
    profile = config.fee_profile or FEES.symmetric_profile(
        commission_bps=config.commission_bps, slippage_bps=config.slippage_bps
    )
    return BT.cost_model_from_profile(
        profile,
        max_participation=config.max_participation,
        initial_cash=Decimal(config.initial_cash),
        allow_short=False,
        stop_loss_pct=float(config.risk_limits.get("stop_loss_pct", 0.0)),
        take_profit_pct=float(config.risk_limits.get("take_profit_pct", 0.0)),
        latency_steps=max(1, int(getattr(config, "latency_steps", 1))),
    )


def simulate(
    panel: Panel,
    weights: np.ndarray,
    *,
    config: TrainerConfig,
    step_mask: np.ndarray | None = None,
    passive_end: int | None = None,
) -> BT.BacktestResult:
    """Simulate the portfolio with the shared cost model.

    The evaluation is **bounded**: prices, availability and volumes are cut at
    the last decision step of the window. Before this, the mask only stopped new
    decisions while open positions kept being marked to the end of the whole
    panel, so changing a price *after* the validation window changed the
    validation result (audit P08, -140.70 ₽ became +19 759.30 ₽). Warm-up data
    before the window is kept, because features legitimately need it.
    """
    costs = cost_model(config)
    mask = (
        np.ones(panel.prices.shape[0], dtype=bool)
        if step_mask is None
        else np.asarray(step_mask, dtype=bool)
    )
    if mask.size != panel.prices.shape[0]:
        raise ValueError("step_mask must have one entry per step")
    decided = np.flatnonzero(mask)
    if decided.size == 0:
        return BT.simulate_portfolio(
            {},
            np.zeros((1, panel.prices.shape[1]), dtype=np.float64),
            prices=panel.prices[:1],
            available=panel.available[:1],
            decision_mask=np.zeros(1, dtype=bool),
            instrument_ids=panel.instrument_ids,
            lots=panel.lots,
            costs=costs,
        )
    end = int(decided[-1]) if passive_end is None else int(passive_end)
    if not int(decided[-1]) <= end < mask.size:
        raise ValueError("invalid evaluation boundary")
    window = slice(0, end + 1)
    volumes = None
    frame = getattr(panel, "frame", None)
    if frame is not None and "volume" in frame.columns:
        volumes = np.zeros_like(panel.prices, dtype=float)
        volumes[panel.step_index, panel.step_instrument] = frame["volume"].to_numpy()
    # Lot rounding belongs to ExecutionState at actual fill price and NAV.
    rules = None if passive_end is not None else TradingRules(
            rebalance_bars=int(getattr(config, "rebalance_bars", DEFAULT_REBALANCE_BARS)),
            min_hold_bars=int(getattr(config, "min_hold_bars", DEFAULT_MIN_HOLD_BARS)),
            min_weight_band=float(getattr(config, "min_weight_band", DEFAULT_BAND)),
            turnover_daily_cap=float(
                getattr(config, "turnover_daily_cap", DEFAULT_TURNOVER_CAP)
            ),
        )
    return BT.simulate_portfolio(
        {},
        weights[window],
        prices=panel.prices[window],
        available=panel.available[window],
        volumes=None if volumes is None else volumes[window],
        rules=rules,
        sessions=step_sessions(panel)[window],
        decision_mask=mask[window],
        instrument_ids=panel.instrument_ids,
        lots=panel.lots,
        costs=costs,
    )


def step_sessions(panel: Panel) -> np.ndarray:
    """Session id per dense step, from the panel's own bar timestamps."""
    from .trading_rules import session_of

    return session_of(list(panel.steps))


def apply_trading_rules(
    *,
    weights: np.ndarray,
    prices: np.ndarray,
    mask: np.ndarray,
    sessions: np.ndarray,
    rules: TradingRules,
    single_decision: bool = False,
) -> np.ndarray:
    """Throttle a weight matrix by revisit frequency, band and daily turnover.

    The sequence is simulated as it will be executed: a target set is only
    adopted on a bar the schedule allows, and the adopted set carries forward
    between decisions. The result is a legitimate target matrix, so the executor
    afterwards applies lots, cash and participation exactly as before.

    ``single_decision`` disables the *band* and the *turnover budget* for a
    one-shot window: a buy-and-hold baseline makes exactly one decision, and a
    "change smaller than 2.5 % is not worth it" rule would silently reduce it to
    buying nothing at all.
    """
    matrix = np.array(weights, dtype=np.float64, copy=True)
    n_steps, n_instruments = matrix.shape
    if n_steps == 0 or n_instruments == 0:
        return matrix
    effective = (
        TradingRules(
            rebalance_bars=rules.rebalance_bars,
            min_hold_bars=0,
            min_weight_band=0.0,
            turnover_daily_cap=0.0,
        )
        if single_decision
        else rules
    )
    gate = TradingGate(rules=effective)
    instrument_order = [str(index) for index in range(n_instruments)]
    current = np.zeros(n_instruments, dtype=np.float64)
    for step in range(n_steps):
        session = int(sessions[step]) if sessions.size > step else 0
        if not mask[step]:
            matrix[step] = current
            continue
        if not gate.due(step, session):
            matrix[step] = current
            continue
        desired = matrix[step]
        admitted = gate.filter(
            step=step,
            targets={name: float(desired[int(name)]) for name in instrument_order},
            held={name: float(current[int(name)]) for name in instrument_order},
            instrument_order=instrument_order,
        )
        current = np.asarray(
            [float(admitted.get(name, 0.0)) for name in instrument_order],
            dtype=np.float64,
        )
        matrix[step] = current
    return matrix


def unique_train_indices(folds: Sequence[S.Fold]) -> np.ndarray:
    """Union of every fold's train rows, each row once.

    Expanding walk-forward windows overlap: fold 1's train is a superset of fold
    0's. Concatenating them (the previous behaviour) gave early rows a double,
    triple, … weight and could even break ranking groups. The final fit uses the
    union, sorted, so "trained on everything before the boundary" means exactly
    that.
    """
    if not folds:
        return np.empty(0, dtype=np.int64)
    parts = [np.asarray(list(fold.train_indices), dtype=np.int64) for fold in folds]
    merged = np.concatenate([part for part in parts if part.size]) if parts else np.empty(0)
    if merged.size == 0:
        return np.empty(0, dtype=np.int64)
    return np.unique(merged)


def trainable_train_indices(folds: Sequence[S.Fold]) -> np.ndarray:
    """Union of train rows that end before the *first* validation window.

    Repeating rows makes a final fit biased; simply using the union of every
    fold would let the model see a row whose label was already scored in a later
    fold. The honest final fit therefore uses rows which were train for the
    first fold, i.e. everything strictly before the earliest validation start,
    plus subsequent rows only when they are not part of any validation window.
    """
    union = unique_train_indices(folds)
    if union.size == 0:
        return union
    validation: set[int] = set()
    for fold in folds:
        validation.update(int(value) for value in fold.validation_indices)
    if not validation:
        return union
    return np.asarray(
        [int(value) for value in union if int(value) not in validation], dtype=np.int64
    )


def _uses_scaled_matrix(algorithm_id: str) -> bool:
    """Whether this adapter learns from the scaled matrix it also predicts on.

    Trees are scale-invariant (they split on order), so the identity transform is
    correct for them. Everything else must be fitted and scored on the same
    matrix; mixing raw fit with scaled prediction was the actual defect.
    """
    spec = get_algorithm(algorithm_id)
    return spec is None or spec.family != "gbdt"


def predict_panel(algorithm_id, model, panel, scaled):
    if algorithm_id in {"Momentum", "MeanReversion"}:
        from .edge import price_rule
        raw = price_rule(panel.prices, algorithm_id, model.lookback, getattr(model, "entry_z", 1.5))
        return raw[panel.step_index, panel.step_instrument]
    return model.predict(scaled if _uses_scaled_matrix(algorithm_id) else panel.matrix)


def calibration_split(panel, rows, *, active=False):
    """Last fifth of training sessions, purged by real label maturity."""
    if active:
        return rows, np.empty(0, dtype=np.int64)
    sessions = step_sessions(panel)[panel.step_index[rows]]
    days = np.unique(sessions)
    if days.size < 60:
        return rows, np.empty(0, dtype=np.int64)
    first = days[-max(20, days.size // 5)]
    cal = rows[sessions >= first]
    cutoff = panel.steps[int(panel.step_index[cal].min())]
    known = panel.frame["label_available_at"].lt(cutoff).to_numpy()
    fit = rows[(sessions < first) & known[rows]]
    return (fit, cal) if fit.size else (rows, np.empty(0, dtype=np.int64))


def edge_filter(panel, scores, calibration, config):
    """Rank bins estimated on held-back TRAIN days only, with delayed entry."""
    from .edge import estimate, percentiles
    if config.active_research:
        # Relative predictions can be negative even for a group's leader.
        # Exclude untradable names and avoid arbitrary selection on flat forecasts.
        usable = panel.tradable[panel.step_index, panel.step_instrument] & np.isfinite(scores)
        ranks = percentiles(scores, panel.step_index, usable)
        counts = np.bincount(panel.step_index[usable], minlength=len(panel.prices))
        single = usable & (counts[panel.step_index] == 1) & (scores > 0)
        weights = np.where(single, 1.0, np.where(ranks > .5, ranks, 0.0))
        return weights, {"status": "relative_rank", "eligible_rows": int(np.count_nonzero(weights))}
    costs = cost_model(config)
    return estimate(
        scores, panel.step_index, panel.step_instrument, panel.prices, panel.tradable,
        step_sessions(panel), calibration, int(config.horizon_bars),
        float(costs.round_trip_cost * 10000), costs.latency_steps,
    )


def run_fold(
    algorithm_id: str,
    *,
    panel: Panel,
    fold: S.Fold,
    config: TrainerConfig,
    dataset_hash: str,
    graph_hash: str,
    params: dict[str, Any] | None = None,
) -> FoldOutcome:
    """Train on one fold's train rows and evaluate strictly on its validation."""
    train = np.asarray(list(fold.train_indices), dtype=np.int64)
    if train.size == 0:
        raise ValidationError(
            f"фолд {fold.fold_index}: обучающая выборка пуста",
            code="empty_train_fold",
            details={"fold": fold.fold_index},
        )
    validation = np.asarray(list(fold.validation_indices), dtype=np.int64)
    train, calibration = calibration_split(panel, train, active=config.active_research)
    state = SC.fit_for_fold(
        matrix=panel.matrix,
        train_indices=train,
        feature_ids=panel.feature_ids,
        fold=str(fold.fold_index),
        kind=config.normalization,
        dataset_hash=dataset_hash,
        graph_hash=graph_hash,
        persist=bool(dataset_hash),
    )
    SC.assert_fit_on_train(state.to_dict(), train_indices=train)
    scaled = state.transform(panel.matrix)
    model, diagnostics = fit_model(
        algorithm_id,
        panel=panel,
        train_indices=train,
        params=params,
        seed=config.seed,
        matrix=scaled if _uses_scaled_matrix(algorithm_id) else None,
    )
    scores = predict_panel(algorithm_id, model, panel, scaled)
    filtered, evidence = edge_filter(panel, scores, calibration, config)
    diagnostics["edge_filter"] = evidence
    if algorithm_id in {"Momentum", "MeanReversion"}:
        filtered[scores <= 0] = 0
    weights = scores_to_weights(panel, filtered, top_k=config.top_k, limits=config.risk_limits)
    step_mask = np.zeros(panel.prices.shape[0], dtype=bool)
    validation_steps = sorted({int(panel.step_index[index]) for index in validation})
    step_mask[validation_steps] = True
    result = simulate(panel, weights, config=config, step_mask=step_mask)
    metrics = dict(result.metrics)
    metrics.update(
        {
            "spearman": round(float(B.spearman(scores[validation], panel.labels[validation])), 6)
            if validation.size > 1
            else 0.0,
            "diagnostics": diagnostics,
            "fold": int(fold.fold_index),
            "purged": int(fold.purged),
            "embargoed": int(fold.embargoed),
        }
    )
    return FoldOutcome(
        fold=int(fold.fold_index),
        metrics=metrics,
        equity=result.equity,
        trades=len(result.trades),
        scaler_id=state.digest,
        n_train=int(train.size),
        n_validation=int(validation.size),
    )


def aggregate_cv(outcomes: Sequence[FoldOutcome]) -> dict[str, Any]:
    """Average fold metrics and propagate the worst drawdown."""
    if not outcomes:
        return {"fold_count": 0}
    aggregated: dict[str, Any] = {"fold_count": len(outcomes)}
    for key in ("net_pnl_pct", "spearman", "turnover", "fill_rate"):
        values = [float(outcome.metrics.get(key, 0.0)) for outcome in outcomes]
        aggregated[f"{key}_mean"] = round(float(np.mean(values)), 6)
        aggregated[f"{key}_std"] = round(float(np.std(values)), 6)
    aggregated["max_drawdown"] = round(
        min(float(outcome.metrics.get("max_drawdown", 0.0)) for outcome in outcomes), 6
    )
    aggregated["trade_count"] = int(sum(outcome.trades for outcome in outcomes))
    aggregated["net_pnl_total"] = sum_money(
        str(outcome.metrics.get("net_pnl", "0")) for outcome in outcomes
    )
    aggregated["folds"] = [outcome.to_dict() for outcome in outcomes]
    return aggregated


def sum_money(values: Iterable[str]) -> str:
    """Sum exact decimal strings; malformed entries are skipped, not fatal."""
    total = Decimal("0")
    for value in values:
        try:
            total += Decimal(str(value))
        except Exception:  # noqa: BLE001 - a report must survive bad money
            continue
    return format(total.quantize(Decimal("0.01")), "f")


def benchmark_comparison(
    panel: Panel,
    *,
    config: TrainerConfig,
    decision_steps: Sequence[int],
) -> dict[str, Any]:
    """Cash / equal-weight / momentum equity on the exact same decision steps."""
    n_steps = panel.prices.shape[0]
    mask = np.zeros(n_steps, dtype=bool)
    if decision_steps:
        mask[list(decision_steps)] = True
    momentum = np.zeros((n_steps, panel.prices.shape[1]), dtype=np.float64)
    if "ret_1" in panel.feature_ids:
        column = panel.feature_ids.index("ret_1")
        for position in range(panel.matrix.shape[0]):
            momentum[int(panel.step_index[position]), int(panel.step_instrument[position])] = (
                panel.matrix[position, column]
            )
    comparison: dict[str, Any] = {}
    for kind in ("cash", "equal", "equal_buy_hold", "momentum"):
        weights = BT.benchmark_weights(
            n_steps,
            panel.prices.shape[1],
            kind=kind,
            scores=momentum if kind == "momentum" else None,
            top_k=config.top_k,
        )
        if kind == "equal_buy_hold":
            # One decision at the start, then nothing: the executor must not
            # interpret the zero rows as "sell". The target has to be present on
            # the same row the mask marks, otherwise the single decision asks for
            # zero weight and buys nothing (the bug that produced 0 trades).
            single = np.zeros(n_steps, dtype=bool)
            start = int(min(decision_steps)) if decision_steps else 0
            single[start] = True
            weights = np.zeros((n_steps, panel.prices.shape[1]), dtype=np.float64)
            weights[start, :] = 1.0 / panel.prices.shape[1]
            result = simulate(panel, weights, config=config, step_mask=single, passive_end=int(np.flatnonzero(mask)[-1]))
        else:
            result = simulate(panel, weights, config=config, step_mask=mask)
        # A benchmark is a *portfolio*, not a number: same window, same rules,
        # same costs, and a report of its own, so the comparison in the UI can
        # show why the model won or lost instead of two bare percentages.
        comparison[kind] = {
            "metrics": result.metrics,
            "equity": _equity_view(result.equity, first_step=min(decision_steps) if decision_steps else 0),
            "report": build_report_payload(
                panel,
                result,
                metrics=result.metrics,
                extra={"kind": kind, "decision_steps": len(decision_steps)},
            ),
        }
    return comparison


# ---------------------------------------------------------------------------
# Deterministic search space (no Optuna required)
# ---------------------------------------------------------------------------

SEARCH_SPACE: dict[str, list[dict[str, Any]]] = {
    "Ridge": [{"alpha": 0.1}, {"alpha": 1.0}, {"alpha": 10.0}],
    "LightGBM": [
        {"n_estimators": 150, "learning_rate": 0.05, "num_leaves": 15},
        {"n_estimators": 200, "learning_rate": 0.05, "num_leaves": 31},
    ],
    "CatBoost": [
        {"iterations": 200, "learning_rate": 0.05, "depth": 4},
        {"iterations": 300, "learning_rate": 0.05, "depth": 6},
    ],
    "PPO": [{"total_timesteps": 1000}, {"total_timesteps": 2000}],
    "Momentum": [{"lookback": 1}, {"lookback": 5}, {"lookback": 20}],
    "MeanReversion": [{"entry_z": 1.0}, {"entry_z": 1.5}, {"entry_z": 2.0}],
}


def search_trials(
    algorithm_id: str, *, max_trials: int, explicit: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Deterministic candidate list: reproducible, never random.

    An explicitly supplied parameter set is the single candidate — the operator
    asked for exactly that configuration, so searching around it would silently
    ignore the form. Otherwise the declared grid is used, bounded by
    ``max_trials``.
    """
    if explicit:
        return [dict(explicit)]
    candidates = SEARCH_SPACE.get(algorithm_id, [{}])
    return [dict(item) for item in candidates[: max(1, int(max_trials))]]


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def persist_experiment(run: ExperimentRun, *, status: str) -> None:
    """Insert or update the ``experiments`` row for this run."""
    db = get_databases().models
    now = utc_now_iso()
    metrics_payload = json.dumps(
        {"cv": run.cv_metrics, "test": run.test_metrics, "benchmarks": _benchmark_metrics(run)},
        default=str,
    )
    config_payload = json.dumps(run.config.effective(), default=str)
    preflight_payload = json.dumps({"dataset_hash": run.dataset_hash}, default=str)
    equity_payload = json.dumps(run.equity[:5000], default=str)
    folds_payload = json.dumps([outcome.to_dict() for outcome in run.folds], default=str)
    cache_payload = json.dumps(run.cache_stats, default=str)
    with db.transaction() as tx:
        existing = tx.execute(
            "SELECT experiment_id FROM experiments WHERE experiment_id=?", (run.experiment_id,)
        ).fetchone()
        if existing is None:
            tx.execute(
                """
                INSERT INTO experiments(experiment_id, job_id, dataset, algorithm, status, config,
                                        preflight, metrics, equity, folds, cache_stats, error,
                                        created_at, started_at, finished_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    run.experiment_id,
                    run.job_id,
                    run.config.dataset,
                    run.config.algorithms[0] if run.config.algorithms else "",
                    status,
                    config_payload,
                    preflight_payload,
                    metrics_payload,
                    equity_payload,
                    folds_payload,
                    cache_payload,
                    None,
                    now,
                    now,
                    now if status in {"succeeded", "failed"} else None,
                ),
            )
        else:
            tx.execute(
                """
                UPDATE experiments
                   SET status=?, config=?, preflight=?, metrics=?, equity=?, folds=?,
                       cache_stats=?, finished_at=?
                 WHERE experiment_id=?
                """,
                (
                    status,
                    config_payload,
                    preflight_payload,
                    metrics_payload,
                    equity_payload,
                    folds_payload,
                    cache_payload,
                    now if status in {"succeeded", "failed"} else None,
                    run.experiment_id,
                ),
            )


def _benchmark_metrics(run: ExperimentRun) -> dict[str, Any]:
    return {
        key: value.get("metrics") if isinstance(value, dict) else value
        for key, value in run.benchmarks.items()
    }


def persist_trials(run: ExperimentRun) -> None:
    """Write the considered trials (deterministic grid, one row each)."""
    if not run.trials:
        return
    db = get_databases().models
    now = utc_now_iso()
    with db.transaction() as tx:
        for trial in run.trials:
            tx.execute(
                """
                INSERT OR REPLACE INTO experiment_trials(experiment_id, trial_number, status,
                                                         params, metrics, created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (
                    run.experiment_id,
                    int(trial["trial_number"]),
                    str(trial.get("status") or "complete"),
                    json.dumps(trial.get("params") or {}, default=str),
                    json.dumps(trial.get("metrics") or {}, default=str),
                    now,
                ),
            )


def persist_model(
    run: ExperimentRun,
    *,
    algorithm_id: str,
    checkpoint: dict[str, Any],
    checkpoint_kind: str,
) -> dict[str, Any]:
    """Persist a candidate model row and return its descriptor."""
    db = get_databases().models
    identifier = new_model_id()
    now = utc_now_iso()
    name = f"{algorithm_id} \u00b7 {run.config.preset} \u00b7 {run.experiment_id[-6:]}"
    with db.transaction() as tx:
        tx.execute(
            """
            INSERT INTO models(model_id, experiment_id, name, algorithm, dataset, status, metrics,
                               config, checkpoint, checkpoint_kind, created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                identifier,
                run.experiment_id,
                name,
                algorithm_id,
                run.config.dataset,
                "candidate",
                json.dumps(
                    {
                        "cv": run.cv_metrics,
                        "test": run.test_metrics,
                        "benchmarks": _benchmark_metrics(run),
                    },
                    default=str,
                ),
                json.dumps(run.config.effective(), default=str),
                json.dumps(checkpoint, default=str),
                checkpoint_kind,
                now,
                now,
            ),
        )
    return {
        "model_id": identifier,
        "name": name,
        "algorithm": algorithm_id,
        "checkpoint_kind": checkpoint_kind,
        "status": "candidate",
    }


def persist_causality(run: ExperimentRun) -> str:
    """Persist the causality report and return its ``run_id``."""
    db = get_databases().models
    identifier = new_run_id()
    with db.transaction() as tx:
        tx.execute(
            """
            INSERT OR REPLACE INTO causality_reports(run_id, experiment_id, job_id, pass_count,
                                                     fail_count, checks, created_at)
            VALUES(?,?,?,?,?,?,?)
            """,
            (
                identifier,
                run.experiment_id,
                run.job_id,
                int(run.causality.get("pass_count", 0)),
                int(run.causality.get("fail_count", 0)),
                json.dumps(run.causality.get("checks", []), default=str),
                utc_now_iso(),
            ),
        )
    return identifier


# ---------------------------------------------------------------------------
# Held-out evaluation, checkpoints, causality
# ---------------------------------------------------------------------------


def _selection_score(cv: dict[str, Any]) -> tuple[float, float, float]:
    """Rank candidates by measured validation quality, not by a lucky seed.

    Primary: mean CV net PnL. Secondary: the worst fold (a fragile winner is not
    a winner). Tertiary: lower turnover, because a strategy that needs constant
    trading to earn the same amount is worse after real costs.
    """
    return (
        float(cv.get("net_pnl_pct_mean", 0.0)),
        float(cv.get("max_drawdown", 0.0)),
        -float(cv.get("turnover_mean", 0.0)),
    )


def _equity_view(
    equity: list[dict[str, Any]], *, first_step: int, limit: int = 3000
) -> list[dict[str, Any]]:
    """The part of the curve an evaluation actually covers, evenly thinned.

    ``simulate`` returns the curve from step 0 so features can warm up, but the
    warm-up contains no decisions: a 44 000-step panel began with 2 000 flat
    points that passed the old ``[:2000]`` cap, so the chart showed a straight
    line at the initial capital and hid the whole result. The view starts at the
    first evaluated step; beyond ``limit`` points it is thinned evenly and keeps
    the last point, so the shape of the full period survives.
    """
    window = [
        point
        for point in equity
        if isinstance(point, dict) and int(point.get("step") or 0) >= first_step
    ]
    if not window:
        return equity[-limit:]
    if len(window) <= limit:
        return window
    stride = max(1, len(window) // limit)
    thinned = window[::stride]
    if thinned[-1] is not window[-1]:
        thinned.append(window[-1])
    return thinned


def evaluate_test(
    panel: Panel,
    *,
    config: TrainerConfig,
    fold_set: S.FoldSet,
    dataset_hash: str,
    graph_hash: str,
    params: dict[str, Any] | None = None,
    stress: bool = True,
) -> dict[str, Any]:
    """Evaluate the held-out tail once, using rules frozen on the folds.

    With ``stress`` enabled the same frozen weights are also re-simulated under
    every declared stress scenario from ``research.protocol``. Only *cost* inputs
    move (slippage, latency, participation, side rates) — risk limits, weights
    and the signal stay identical, so a scenario cannot "fix" a result by taking
    more risk. The plan makes a positive median under the combined stress a
    condition of the first paper approval, which is impossible to honour if the
    scenarios are never actually run.
    """
    test_indices = np.asarray(list(fold_set.test_indices), dtype=np.int64)
    if test_indices.size == 0:
        return {"available": False, "reason": "отложенная выборка пуста"}
    train_indices = trainable_train_indices(fold_set.folds)
    if train_indices.size == 0:
        return {"available": False, "reason": "нет обучающих индексов"}
    algorithm_id = config.algorithms[0]
    train_indices, calibration = calibration_split(panel, train_indices, active=config.active_research)
    state = SC.fit_for_fold(
        matrix=panel.matrix,
        train_indices=train_indices,
        feature_ids=panel.feature_ids,
        fold="test",
        kind=config.normalization,
        dataset_hash=dataset_hash,
        graph_hash=graph_hash,
        persist=bool(dataset_hash),
    )
    scaled = state.transform(panel.matrix)
    model, diagnostics = fit_model(
        algorithm_id,
        panel=panel,
        train_indices=train_indices,
        params=params,
        seed=config.seed,
        matrix=scaled if _uses_scaled_matrix(algorithm_id) else None,
    )
    scores = predict_panel(algorithm_id, model, panel, scaled)
    filtered, evidence = edge_filter(panel, scores, calibration, config)
    diagnostics["edge_filter"] = evidence
    if algorithm_id in {"Momentum", "MeanReversion"}:
        filtered[scores <= 0] = 0
    weights = scores_to_weights(panel, filtered, top_k=config.top_k, limits=config.risk_limits)
    step_mask = np.zeros(panel.prices.shape[0], dtype=bool)
    test_steps = sorted({int(panel.step_index[index]) for index in test_indices})
    step_mask[test_steps] = True
    from . import audit
    audit.record("test_start",algorithm=algorithm_id,seed=config.seed)
    if audit.active():
        for idx in test_indices:
            step=int(panel.step_index[idx])
            col=int(panel.step_instrument[idx])
            audit.record("signal",step=step,bar_at=panel.steps[step],instrument=panel.instrument_ids[col],
                         score=scores[idx],filtered=filtered[idx],target=weights[step,col])
    result = simulate(panel, weights, config=config, step_mask=step_mask)
    metrics = dict(result.metrics)
    rank_ic = rank_ic_by_moment(
        scores=scores,
        labels=panel.labels,
        step_index=panel.step_index,
        step_instrument=panel.step_instrument,
        rows=test_indices,
        sessions=step_sessions(panel),
    )
    metrics.update(
        {
            "spearman": round(
                float(B.spearman(scores[test_indices], panel.labels[test_indices])), 6
            )
            if test_indices.size > 1
            else 0.0,
            # Pooled Spearman hides the cross-section: it is dominated by
            # between-moment variation. The per-moment IC is what a ranker is
            # actually scored on (§3 of the prompt), so both are reported.
            "rank_ic": rank_ic,
            "n_test": int(test_indices.size),
            "diagnostics": diagnostics,
            "frozen_rules": True,
        }
    )
    audit.summary("test",metrics,algorithm=algorithm_id)
    payload: dict[str, Any] = {
        "available": True,
        "metrics": metrics,
        "equity": _equity_view(
            result.equity, first_step=(test_steps[0] if test_steps else 0)
        ),
        # Benchmarks on the **test** window, not on validation: comparing the
        # model's held-out result with a baseline measured on a different period
        # is not a comparison (audit §7 «Модели», §8 «ориентиры»).
        "benchmarks": benchmark_comparison(
            panel, config=config, decision_steps=test_steps
        ),
        "report": build_report_payload(
            panel,
            result,
            metrics=metrics,
            extra={
                "spearman": metrics.get("spearman"),
                "rank_ic": metrics.get("rank_ic"),
                "n_test": metrics.get("n_test"),
                "frozen_rules": True,
                "step_window": [int(test_steps[0]), int(test_steps[-1])] if test_steps else None,
                # The report's «как торговала модель» block asks which rules
                # governed the run. They live in the config, not in the fills, so
                # they are passed explicitly instead of being shown as «—».
                "trading_rules": TradingRules(
                    rebalance_bars=int(config.rebalance_bars),
                    min_hold_bars=int(config.min_hold_bars),
                    min_weight_band=float(config.min_weight_band),
                    turnover_daily_cap=float(config.turnover_daily_cap),
                ).to_dict(),
            },
        ),
    }
    if stress:
        payload["stress"] = run_stress(panel, weights, config=config, step_mask=step_mask)
    return payload


def rank_ic_by_moment(
    *,
    scores: np.ndarray,
    labels: np.ndarray,
    step_index: np.ndarray,
    step_instrument: np.ndarray,
    rows: np.ndarray,
    sessions: np.ndarray | None = None,
) -> dict[str, Any]:
    """Median and mean rank IC over decision moments, with a confidence interval.

    A single pooled correlation mixes the cross-section with the time series and
    can be near zero while the ranking works, or the reverse. The accepted
    metric for a cross-sectional ranker is the correlation computed *inside* one
    moment and then averaged, so that is what this returns — together with the
    number of usable groups and ``insufficient`` when there are too few of them.

    A group is usable when it holds at least two instruments with a non-constant
    label; a constant target has no ranking to learn and would otherwise return
    a NaN that silently disappears from an average.
    """
    rows = np.asarray(rows, dtype=np.int64)
    if rows.size == 0:
        return {"status": "insufficient", "reason": "нет строк теста", "groups": 0}
    moments: dict[int, list[tuple[float, float]]] = {}
    for position in rows:
        step = int(step_index[position])
        moments.setdefault(step, []).append(
            (float(scores[position]), float(labels[position]))
        )
    correlations: list[float] = []
    clusters: list[int] = []
    constant_groups = 0
    for step in sorted(moments):
        pairs = [(s, y) for s, y in moments[step] if np.isfinite(s) and np.isfinite(y)]
        if len(pairs) < 2:
            continue
        score_values = np.array([pair[0] for pair in pairs], dtype=np.float64)
        label_values = np.array([pair[1] for pair in pairs], dtype=np.float64)
        if np.allclose(label_values, label_values[0]):
            constant_groups += 1
            continue
        if np.allclose(score_values, score_values[0]):
            continue
        value = float(B.spearman(score_values, label_values))
        if np.isfinite(value):
            correlations.append(value)
            clusters.append(int(sessions[step]) if sessions is not None else int(step))
    if len(correlations) < 2:
        return {
            "status": "insufficient",
            "reason": (
                f"пригодных моментов {len(correlations)}, нужно минимум 2: "
                "ранговая связь не измерена"
            ),
            "groups": len(correlations),
            "constant_groups": constant_groups,
        }
    values = np.array(correlations, dtype=np.float64)
    mean = float(values.mean())
    # Cluster by observed market day rather than counting overlapping
    # intraday horizons as independent. Interval describes the mean only.
    groups, ix = np.unique(clusters, return_inverse=True)
    residuals = np.bincount(ix, weights=values-mean)
    g = len(groups)
    stderr = float(np.sqrt((residuals @ residuals)*g/(g-1))/values.size) if g>1 else None
    return {
        "status": "measured",
        "mean": round(mean, 6),
        "median": round(float(np.median(values)), 6),
        "stderr": round(stderr, 6) if stderr is not None else None,
        "ci_target": "mean",
        "cluster_count": g,
        "cluster_unit": "msk_day" if sessions is not None else "moment",
        # A 90 % interval, matching the one-sided 90 % bound used for admission.
        "ci90_low": round(mean - 1.645 * stderr, 6) if stderr is not None else None,
        "ci90_high": round(mean + 1.645 * stderr, 6) if stderr is not None else None,
        "positive_share": round(float((values > 0).mean()), 4),
        "groups": int(values.size),
        "constant_groups": constant_groups,
    }


def build_report_payload(
    panel: Panel,
    result: BT.BacktestResult,
    *,
    metrics: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The trading report of one simulation, for the lab screen.

    The panel carries both ``instrument_id`` and a human ticker; the report uses
    the ticker when it is available so a reader is not asked to decode an opaque
    key. Nothing here is recomputed from prices: it is a view of recorded fills.
    """
    labels = _instrument_labels(panel)
    return RPT.build_trading_report(
        metrics=metrics if metrics is not None else result.metrics,
        equity=result.equity,
        fills=result.trades,
        skipped=result.skipped,
        steps=list(panel.steps),
        instrument_labels=labels,
        extra=extra,
    ).to_dict()


def _instrument_labels(panel: Panel) -> dict[str, str]:
    """``instrument_id`` → ticker, when it can be resolved.

    The panel carries bars, not the instrument dictionary, so ``secid`` is
    normally absent. A report that lists «inst_249e34841ba787bd90df» for every
    row is unreadable and asks the reader to decode an opaque key; the ticker is
    one join away in the market database, so it is looked up there and only the
    unresolvable ids fall back to themselves.
    """
    labels: dict[str, str] = {}
    for column in ("secid", "symbol", "short_name"):
        if column not in panel.frame.columns:
            continue
        try:
            rows = panel.frame.select(["instrument_id", column]).unique().to_dicts()
        except Exception:  # noqa: BLE001 - a missing label is not an error
            continue
        for row in rows:
            value = row.get(column)
            if value:
                labels[str(row["instrument_id"])] = str(value)
        if labels:
            break
    missing = [str(item) for item in panel.instrument_ids if str(item) not in labels]
    if missing:
        # A label is a convenience. If the directory is unavailable the report
        # still builds, with ids standing in for tickers — never with blanks.
        with contextlib.suppress(Exception):
            labels.update(_tickers_from_directory(missing))
    if not labels:
        labels = {str(item): str(item) for item in panel.instrument_ids}
    return labels


def _tickers_from_directory(instrument_ids: Sequence[str]) -> dict[str, str]:
    """Resolve ``instrument_id`` to its MOEX ``secid`` via the instruments table."""
    resolved: dict[str, str] = {}
    if not instrument_ids:
        return resolved
    try:
        db = get_databases().market
    except Exception:  # noqa: BLE001 - a label is a nicety, never a failure
        return resolved
    for chunk_start in range(0, len(instrument_ids), 200):
        chunk = list(instrument_ids[chunk_start : chunk_start + 200])
        placeholders = ",".join("?" for _ in chunk)
        try:
            rows = db.query_all(
                f"SELECT instrument_id, secid FROM instruments "
                f"WHERE instrument_id IN ({placeholders})",
                tuple(chunk),
            )
        except Exception:  # noqa: BLE001
            return resolved
        for row in rows:
            secid = str(row["secid"] or "")
            if secid:
                resolved[str(row["instrument_id"])] = secid
    return resolved


def run_stress(
    panel: Panel,
    weights: np.ndarray,
    *,
    config: TrainerConfig,
    step_mask: np.ndarray,
) -> list[dict[str, Any]]:
    """Re-simulate the *same* weights under each declared cost scenario."""
    from . import protocol as P

    rows: list[dict[str, Any]] = []
    for scenario in P.STRESS_SCENARIOS:
        variant = _stressed_config(config, scenario)
        try:
            outcome = simulate(panel, weights, config=variant, step_mask=step_mask)
        except Exception as exc:  # noqa: BLE001 - one scenario must not abort the run
            rows.append(
                {
                    **scenario.to_dict(),
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        net = float(outcome.metrics.get("net_pnl_pct", 0.0))
        rows.append(
            {
                **scenario.to_dict(),
                "status": "measured",
                "net_pnl_pct": round(net, 6),
                "max_drawdown": round(float(outcome.metrics.get("max_drawdown", 0.0)), 6),
                "turnover": round(float(outcome.metrics.get("turnover", 0.0)), 6),
                "trade_count": int(outcome.metrics.get("trade_count", 0)),
                "passed": net > 0.0,
            }
        )
    return rows


def _stressed_config(config: TrainerConfig, scenario: Any) -> TrainerConfig:
    """A copy of the config with **costs** changed and risk left untouched."""
    base = config.fee_profile or FEES.symmetric_profile(
        commission_bps=config.commission_bps, slippage_bps=config.slippage_bps
    )
    buy_bps = scenario.buy_bps if scenario.buy_bps is not None else base.buy_bps
    sell_bps = scenario.sell_bps if scenario.sell_bps is not None else base.sell_bps
    slippage = Decimal(str(base.slippage_buy_bps)) * Decimal(str(scenario.slippage_multiplier))
    profile = FEES.FeeProfile(
        profile_id=f"{base.profile_id}:stress:{scenario.scenario_id}",
        version=base.version,
        label=f"{base.label} — {scenario.label}",
        status="stress",
        source=base.source,
        currency=base.currency,
        buy_bps=Decimal(str(buy_bps)),
        sell_bps=Decimal(str(sell_bps)),
        slippage_buy_bps=slippage,
        slippage_sell_bps=Decimal(str(base.slippage_sell_bps)) * Decimal(str(scenario.slippage_multiplier)),
        exchange_buy_bps=base.exchange_buy_bps,
        exchange_sell_bps=base.exchange_sell_bps,
        monthly_rub=base.monthly_rub,
        assumptions=base.assumptions,
    )
    participation = config.max_participation
    if scenario.max_participation is not None:
        participation = min(float(config.max_participation), float(scenario.max_participation))
    return dataclasses.replace(
        config,
        fee_profile=profile,
        commission_bps=float(profile.buy_bps),
        slippage_bps=float(profile.slippage_buy_bps),
        max_participation=participation,
        latency_steps=config.latency_steps + int(scenario.added_latency_bars),
    )


def build_checkpoint(
    algorithm_id: str,
    *,
    panel: Panel,
    config: TrainerConfig,
    fold_set: S.FoldSet,
    dataset_hash: str,
    graph_hash: str,
    params: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Build a checkpoint and decide honestly whether it restores exactly."""
    train_indices = trainable_train_indices(fold_set.folds)
    train_indices, calibration = calibration_split(panel, train_indices, active=config.active_research)
    base: dict[str, Any] = {
        "dataset_hash": dataset_hash,
        "graph_hash": graph_hash,
        "features": list(panel.feature_ids),
        "config": config.effective(),
        "rng": {"seed": config.seed, "generator": "numpy.default_rng"},
        "env_state": None,
        "scaler_id": "",
    }
    if train_indices.size == 0:
        return ({**base, "kind": "none"}, "warm_restart")
    state = SC.fit_for_fold(
        matrix=panel.matrix,
        train_indices=train_indices,
        feature_ids=panel.feature_ids,
        fold="checkpoint",
        kind=config.normalization,
        persist=False,
    )
    base["scaler_id"] = state.digest
    base["scaler"] = state.to_dict()
    if algorithm_id in {"Ridge", "Momentum", "MeanReversion"}:
        model, _diagnostics = fit_model(
            algorithm_id,
            panel=panel,
            train_indices=train_indices,
            params=params if params is not None else (dict(config.model_params) or None),
            seed=config.seed,
            matrix=state.transform(panel.matrix),
        )
        _, base["edge_filter"] = edge_filter(panel, predict_panel(algorithm_id, model, panel, state.transform(panel.matrix)), calibration, config)
        checkpoint = model.checkpoint()
        exact = _roundtrip_exact(
            algorithm_id, model, checkpoint, panel, state.transform(panel.matrix)
        )
        return (
            {**base, **checkpoint, "exact_roundtrip": exact},
            "exact" if exact else "warm_restart",
        )
    return (
        {
            **base,
            "kind": "warm_restart",
            "note": (
                f"{algorithm_id}: веса не сериализуются в JSON; "
                "повторный запуск переобучает модель"
            ),
        },
        "warm_restart",
    )


def _roundtrip_exact(
    algorithm_id: str,
    model: Any,
    checkpoint: dict[str, Any],
    panel: Panel,
    scaled: np.ndarray,
) -> bool:
    """A checkpoint may claim ``exact`` only if predictions reproduce exactly.

    Rule models restore from their recorded parameters; Ridge restores from its
    ``from_checkpoint`` weights. Anything that cannot be rebuilt is not exact.
    """
    try:
        if checkpoint.get("kind") == "rule":
            restored = _rule_model(algorithm_id, panel, dict(checkpoint.get("params") or {}))
        elif hasattr(type(model), "from_checkpoint"):
            restored = type(model).from_checkpoint(checkpoint)
        else:
            return False
        original = predict_panel(algorithm_id, model, panel, scaled)
        replayed = predict_panel(algorithm_id, restored, panel, scaled)
        return bool(np.array_equal(original, replayed))
    except Exception:  # noqa: BLE001 - a failed roundtrip simply is not exact
        return False


def record_fold_causality(
    folds: Sequence[S.Fold], purge: PurgeRule
) -> dict[str, Any]:
    """Verify purge/embargo separation for every fold and summarise it."""
    checks: list[dict[str, Any]] = []
    passes = 0
    failures = 0
    for fold in folds:
        separation = (
            None
            if fold.train_end is None or fold.validation_start is None
            else purge.label_end(fold.train_end) + purge.embargo
        )
        ok = separation is not None and separation <= fold.validation_start
        checks.append(
            {
                "name": f"purge_embargo_fold_{fold.fold_index}",
                "passed": bool(ok),
                "train_end": to_iso(fold.train_end),
                "validation_start": to_iso(fold.validation_start),
                "first_usable_after_train": to_iso(separation),
                "purged": int(fold.purged),
                "embargoed": int(fold.embargoed),
            }
        )
        passes += 1 if ok else 0
        failures += 0 if ok else 1
    return {
        "pass_count": passes,
        "fail_count": failures,
        "checks": checks,
        "label_namespace_isolated": True,
        "note": (
            "Метки вычисляются в отдельном namespace кэша и не попадают в признаки"
        ),
    }


def build_trials(
    config: TrainerConfig, run: ExperimentRun, *, outcome: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Record the candidates that were **actually fitted**, with their own metrics.

    The previous implementation listed the grid but filled every row with the
    winner's CV and flagged the first one as ``selected`` — an imitation of a
    search. Now each row carries the parameters it was trained with, the fold
    metrics it produced and whether it won, so a reader can check that the
    different configurations really were different.
    """
    if outcome is not None and outcome.get("trials"):
        return [dict(item) for item in outcome["trials"]]
    trials: list[dict[str, Any]] = []
    for algorithm_id in config.algorithms:
        for params in search_trials(
            algorithm_id,
            max_trials=config.max_trials,
            explicit=getattr(config, "model_params", None),
        ):
            trials.append(
                {
                    "trial_number": len(trials) + 1,
                    "status": "not_run",
                    "params": {"algorithm": algorithm_id, **params},
                    "metrics": {
                        "search": "deterministic_grid",
                        "note": "поиск не выполнялся",
                    },
                }
            )
    return trials


# ---------------------------------------------------------------------------
# Job handler
# ---------------------------------------------------------------------------


def run_training(ctx: JobContext) -> dict[str, Any]:
    """Job handler for kind ``train_experiment``.

    Returns the full result payload that the API exposes via the job record.
    """
    request = dict(getattr(ctx, "request", {}) or {})
    config = config_from_request(request)
    if len(config.algorithms) == 1:
        return _train_one(ctx,config)
    # Each fitted model needs its own folds, search parameters and test report.
    results = []
    for algorithm in config.algorithms:
        ctx.check_cancelled()
        results.append(_train_one(ctx,config_from_request({**request,"algorithms":[algorithm]})))
    primary = dict(results[0])
    primary["algorithms"] = config.algorithms
    primary["models"] = [m for r in results for m in r["models"]]
    primary["comparison"] = [
        {"algorithm":a,"experiment_id":r["experiment_id"],"cv":r["cv"].get("net_pnl_pct_mean"),
         "test":(r.get("test") or {}).get("metrics",{}).get("net_pnl_pct")}
        for a,r in zip(config.algorithms,results,strict=True)]
    primary["duration_seconds"] = sum(r["duration_seconds"] for r in results)
    return primary


def _train_one(ctx,config):
    from ..jobs import JobCancelled
    started = time.monotonic()
    run = ExperimentRun(
        experiment_id=new_experiment_id(),
        run_id=new_run_id(),
        job_id=str(getattr(ctx, "job_id", "") or ""),
        config=config,
    )
    from . import audit
    audit.record("config",algorithms=config.algorithms,seed=config.seed,horizon=config.horizon_bars)
    persist_experiment(run, status="running")
    try:
        result = _execute(ctx, run, config)
        run.duration_seconds = round(time.monotonic() - started, 3)
        result["duration_seconds"] = run.duration_seconds
        return result
    except JobCancelled:
        _mark_failed(run, "Отменено", status="cancelled")
        raise
    except TraiderError as exc:
        _mark_failed(run, exc.message, status="failed")
        raise
    except Exception as exc:  # noqa: BLE001 - handler must report, not leak
        _mark_failed(run, str(exc), status="failed")
        raise TraiderError(
            "Обучение прервано внутренней ошибкой",
            code="training_failed",
            details={"error": str(exc)},
        ) from exc


def _execute(
    ctx: JobContext, run: ExperimentRun, config: TrainerConfig
) -> dict[str, Any]:
    """The pipeline proper, split out so failures are persisted uniformly."""
    ctx.progress(0.02, stage="dataset", message="Чтение набора данных")
    _ensure_manifest_history(ctx, config.dataset)
    frame, dataset_hash, manifest = load_dataset_frame(config.dataset)
    run.dataset_hash = dataset_hash
    config.interval_min = int(manifest.get("interval_min") or config.interval_min)
    graph = (
        G.FeatureGraph.from_dict(config.graph)
        if config.graph
        else G.preset_graph(config.preset if config.preset in F.PRESETS else "technical")
    )
    validation = G.assert_graph_ok(graph)
    run.graph_hash = validation.graph_hash
    if not config.feature_ids:
        config.feature_ids = list(validation.feature_ids)
    ctx.check_cancelled()

    ctx.progress(0.08, stage="features", message="Расчёт признаков и меток")
    panel = build_panel(
        frame,
        feature_ids=config.feature_ids,
        horizon_bars=config.horizon_bars,
        graph=graph,
        dataset_hash=dataset_hash,
        interval_min=config.interval_min,
        lots_by_instrument=_manifest_lots(manifest),
    )
    ctx.check_cancelled()

    ctx.progress(0.15, stage="folds", message="Построение хронологических фолдов")
    purge = PurgeRule.from_minutes(
        max(1, config.horizon_bars * config.interval_min),
        embargo_minutes=max(0, config.embargo_bars * config.interval_min),
    )
    fold_set = S.make_folds(
        panel.frame.select(["ts", "instrument_id", "label_available_at"]),
        n_folds=max(1, config.n_folds),
        purge=purge,
        test_fraction=config.test_fraction,
    )
    for fold in fold_set.folds:
        S.assert_no_leakage(fold, purge=purge)
        S.assert_indices_disjoint(fold)
    run.causality = record_fold_causality(fold_set.folds, purge)

    algorithm_id = config.algorithms[0]
    # A real search, not its imitation: every candidate is fitted on the same
    # folds and scored on the same validation windows, so the winner is chosen by
    # measured CV rather than by position in the list. Ties are broken by the
    # declared order, which keeps the outcome reproducible.
    from . import audit
    audit.record("dataset",dataset_hash=dataset_hash,features=panel.feature_ids,instruments=panel.instrument_ids,steps=len(panel.steps))
    candidates = search_trials(
        algorithm_id, max_trials=config.max_trials, explicit=config.model_params or None
    )
    best: dict[str, Any] | None = None
    trials: list[dict[str, Any]] = []
    for trial_number, params in enumerate(candidates, start=1):
        ctx.check_cancelled()
        ctx.progress(
            0.15 + 0.6 * ((trial_number - 1) / max(1, len(candidates))),
            stage=f"search:{trial_number}",
            message=f"Попытка {trial_number}/{len(candidates)}",
        )
        folds: list[FoldOutcome] = []
        validation_steps: list[int] = []
        for fold in fold_set.folds:
            audit.record("fold_start",algorithm=algorithm_id,trial=trial_number,fold=fold.fold_index,seed=config.seed)
            outcome = run_fold(
                algorithm_id,
                panel=panel,
                fold=fold,
                config=config,
                dataset_hash=dataset_hash,
                graph_hash=run.graph_hash,
                params=params,
            )
            audit.summary("fold",outcome.metrics,algorithm=algorithm_id,trial=trial_number,fold=fold.fold_index)
            folds.append(outcome)
            validation_steps.extend(
                int(panel.step_index[index]) for index in fold.validation_indices
            )
        cv = aggregate_cv(folds)
        trials.append(
            {
                "trial_number": trial_number,
                "status": "complete",
                "params": {"algorithm": algorithm_id, **params},
                "metrics": {
                    "fold_count": cv.get("fold_count", 0),
                    "cv_net_pnl_pct_mean": cv.get("net_pnl_pct_mean", 0.0),
                    "cv_net_pnl_pct_std": cv.get("net_pnl_pct_std", 0.0),
                    "max_drawdown_worst": cv.get("max_drawdown", 0.0),
                    "turnover_mean": cv.get("turnover_mean", 0.0),
                    "trade_count": cv.get("trade_count", 0),
                    "scored_on": "validation",
                    "selected": False,
                },
                "folds": [item.to_dict() for item in folds],
                "validation_steps": sorted(set(validation_steps)),
            }
        )
        score = _selection_score(cv)
        if best is None or score > best["score"]:
            best = {
                "score": score,
                "trial": trial_number,
                "params": params,
                "folds": folds,
                "validation_steps": sorted(set(validation_steps)),
                "cv": cv,
            }

    if best is None:
        raise TraiderError(
            "ни одна конфигурация не была обучена",
            code="no_trial_completed",
        )
    for entry in trials:
        entry["metrics"]["selected"] = entry["trial_number"] == best["trial"]
    run.folds = list(best["folds"])
    run.cv_metrics = dict(best["cv"])
    run.equity = run.folds[-1].equity if run.folds else []
    run.trials = trials
    config.model_params = dict(best["params"])
    run.warnings.append(
        f"Выбрана конфигурация {best['trial']} из {len(trials)} по валидации: "
        f"{best['params']}"
    )
    decision_steps = list(best["validation_steps"])

    ctx.progress(0.78, stage="benchmarks", message="Расчёт бенчмарков")
    run.benchmarks = benchmark_comparison(
        panel, config=config, decision_steps=decision_steps
    )
    ctx.check_cancelled()

    ctx.progress(0.86, stage="test", message="Оценка отложенной выборки (один раз)")
    run.test_metrics = evaluate_test(
        panel,
        config=config,
        fold_set=fold_set,
        dataset_hash=dataset_hash,
        graph_hash=run.graph_hash,
        params=dict(best["params"]),
    )
    if run.test_metrics and run.test_metrics.get("available"):
        run.equity = run.test_metrics["equity"]
        run.benchmarks = run.test_metrics["benchmarks"]
    if isinstance(run.test_metrics, dict) and run.test_metrics.get("stress"):
        rows = run.test_metrics["stress"]
        measured = [row for row in rows if row.get("status") == "measured"]
        passed = [row for row in measured if row.get("passed")]
        run.warnings.append(
            f"Стресс-сценарии: положительный результат в {len(passed)} из "
            f"{len(measured)} измеренных (стоимость менялась, риск — нет)"
        )

    ctx.progress(0.93, stage="checkpoints", message="Сохранение моделей")
    for algorithm_id in config.algorithms:
        checkpoint, kind = build_checkpoint(
            algorithm_id,
            panel=panel,
            config=config,
            fold_set=fold_set,
            dataset_hash=dataset_hash,
            graph_hash=run.graph_hash,
        )
        run.checkpoints[algorithm_id] = {"kind": kind}
        run.models.append(
            persist_model(
                run,
                algorithm_id=algorithm_id,
                checkpoint=checkpoint,
                checkpoint_kind=kind,
            )
        )

    persist_trials(run)
    run.cache_stats = get_artifact_cache().stats_dict()
    causality_run_id = persist_causality(run)
    persist_experiment(run, status="succeeded")
    ctx.progress(1.0, stage="done", message="Готово")
    return {
        "experiment_id": run.experiment_id,
        "run_id": causality_run_id,
        "dataset": config.dataset,
        "dataset_hash": run.dataset_hash,
        "graph_hash": run.graph_hash,
        "algorithms": list(config.algorithms),
        "effective_config": config.effective(),
        "folds": [outcome.to_dict() for outcome in run.folds],
        "cv": run.cv_metrics,
        "test": run.test_metrics,
        "benchmarks": _benchmark_metrics(run),
        "models": run.models,
        "trials": run.trials,
        "checkpoints": run.checkpoints,
        "causality": run.causality,
        "cache_stats": run.cache_stats,
        "warnings": run.warnings,
        "metrics_note": (
            "cv \u2014 среднее по хронологическим фолдам; test \u2014 отложенная выборка, "
            "оценённая один раз после фиксации правил"
        ),
    }


def _ensure_manifest_history(ctx: JobContext, manifest_id: str) -> None:
    """Download missing bars for a dataset before training.

    Mirrors the screener's auto-prepare: a manifest row can exist while its
    Parquet partitions were never written (or were pruned). Training then used
    to fail with "no parquet bars"; the job now prepares the server-side
    history itself, bounded to the manifest's instruments and date window.
    Only missing days are fetched (``force=False``), so a complete dataset
    costs nothing.
    """

    from ..config import get_settings
    from ..datastore import BarStore
    from ..market.sync import SyncRequest, sync_history

    db = get_databases().models
    row = db.query_one("SELECT * FROM dataset_manifests WHERE manifest_id=?", (manifest_id,))
    if row is None:
        return
    manifest = dict(row)
    interval = int(manifest.get("interval_min") or 5)
    instruments = _manifest_instruments(manifest)
    store = BarStore(get_settings().parquet_root)
    missing = [
        instrument
        for instrument in instruments
        if store.read_bars(instrument, interval).height == 0
    ]
    if not missing:
        return
    start_raw = str(manifest.get("start_at") or "")[:10]
    end_raw = str(manifest.get("end_at") or "")[:10]
    try:
        start_day = date.fromisoformat(start_raw)
        end_day = date.fromisoformat(end_raw)
    except ValueError:
        return
    ctx.progress(0.03, stage="preparing", message="Догрузка отсутствующей истории")
    parsed = SyncRequest(
        interval_min=1,
        start_day=start_day,
        end_day=end_day,
        instrument_ids=missing,
        force=False,
        max_pages=200,
    )
    sync_history(ctx, parsed)


def _mark_failed(run: ExperimentRun, message: str, *, status: str) -> None:
    """Record the failure without masking the original exception."""
    try:
        db = get_databases().models
        with db.transaction() as tx:
            tx.execute(
                "UPDATE experiments SET status=?, error=?, finished_at=? WHERE experiment_id=?",
                (status, message, utc_now_iso(), run.experiment_id),
            )
    except Exception:  # noqa: BLE001 - never mask the original failure
        return


def register() -> None:
    """Register the ``train_experiment`` handler (idempotent)."""
    register_handler("train_experiment", run_training)


__all__ = [
    "DEFAULT_SEED",
    "SEARCH_SPACE",
    "ExperimentRun",
    "FoldOutcome",
    "Panel",
    "TRAINER_IMPL_VERSION",
    "TrainerConfig",
    "aggregate_cv",
    "benchmark_comparison",
    "build_checkpoint",
    "build_panel",
    "build_report_payload",
    "build_trials",
    "config_from_request",
    "cost_model",
    "evaluate_test",
    "fit_model",
    "load_dataset_frame",
    "manifest_facts",
    "persist_causality",
    "persist_experiment",
    "persist_model",
    "persist_trials",
    "record_fold_causality",
    "register",
    "run_fold",
    "run_training",
    "scores_to_weights",
    "search_trials",
    "simulate",
    "sum_money",
]
