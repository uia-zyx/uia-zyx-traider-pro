"""Acceptance tests for the research layer.

Covers the eight invariants the spec calls out explicitly:

1. a future mutation cannot change a past feature value;
2. prefix invariance — computing on a prefix equals slicing the full result;
3. scalers are fitted on train rows only (and refuse "all rows" silently);
4. folds are chronological and purge/embargo leave no overlap;
5. a graph with a label leak is a hard error, and cycles are reported;
6. the artifact cache returns identical payloads and rebuilds on graph change;
7. a Ridge baseline produces finite, comparable metrics;
8. SAC/TD3 are refused with an explicit, readable reason.

Every test writes into a temporary data directory so nothing touches the real
profile and tests cannot influence each other.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl
import pytest

from traider.cache import CacheKey, get_artifact_cache, reset_artifact_cache
from traider.causality import PurgeRule
from traider.config import reset_settings_cache
from traider.db import reset_databases
from traider.errors import ProviderUnavailableError, TraiderError, ValidationError
from traider.research import backtest as BT
from traider.research import baselines as B
from traider.research import features as F
from traider.research import graph as G
from traider.research import scalers as SC
from traider.research import splits as S
from traider.research.registry import get_algorithm

INSTRUMENTS = ("SBER", "GAZP", "LKOH", "ROSN")


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point every subsystem at a throwaway directory and reset its caches."""
    monkeypatch.setenv("TRAIDER_DATA_DIR", str(tmp_path))
    reset_settings_cache()
    reset_databases()
    reset_artifact_cache()
    yield
    reset_artifact_cache()
    reset_databases()
    reset_settings_cache()


def make_bars(
    *,
    instruments: tuple[str, ...] = INSTRUMENTS,
    rows: int = 200,
    seed: int = 11,
) -> pl.DataFrame:
    """Deterministic synthetic bars with a real ``available_at`` delay."""
    rng = np.random.default_rng(seed)
    payload: list[dict[str, object]] = []
    for index, instrument in enumerate(instruments):
        price = 200.0 + index * 40.0
        for step in range(rows):
            ts = datetime(2024, 1, 1, 7, 0, tzinfo=UTC) + timedelta(minutes=5 * step)
            price = max(1.0, price * (1.0 + float(rng.normal(0.0, 0.004))))
            payload.append(
                {
                    "ts": ts,
                    "available_at": ts + timedelta(minutes=1),
                    "open": price,
                    "high": price * 1.003,
                    "low": price * 0.997,
                    "close": price,
                    "volume": float(rng.integers(1000, 9000)),
                    "value": price * 5000.0,
                    "interval_min": 5,
                    "instrument_id": instrument,
                    "revision": 0,
                }
            )
    return pl.DataFrame(payload).sort(["instrument_id", "ts"])


# ---------------------------------------------------------------------------
# 1. Future mutation cannot reach the past
# ---------------------------------------------------------------------------


def test_future_mutation_does_not_change_past_features() -> None:
    """Rewriting the tail of the series must leave earlier feature rows intact."""
    frame = make_bars(rows=160)
    feature_ids = list(F.preset_features("technical"))
    baseline = F.compute_features(frame, feature_ids, trim=True)

    cutoff = datetime(2024, 1, 1, 17, 0, tzinfo=UTC)
    mutated = frame.with_columns(
        pl.when(pl.col("ts") > cutoff)
        .then(pl.col("close") * 5.0)
        .otherwise(pl.col("close"))
        .alias("close"),
        pl.when(pl.col("ts") > cutoff)
        .then(pl.col("close") * 5.0)
        .otherwise(pl.col("high"))
        .alias("high"),
        pl.when(pl.col("ts") > cutoff)
        .then(pl.col("close") * 5.0)
        .otherwise(pl.col("low"))
        .alias("low"),
        pl.when(pl.col("ts") > cutoff)
        .then(pl.col("volume") * 9.0)
        .otherwise(pl.col("volume"))
        .alias("volume"),
    )
    recomputed = F.compute_features(mutated, feature_ids, trim=True)

    past = baseline.filter(pl.col("ts") <= cutoff)
    past_after = recomputed.filter(pl.col("ts") <= cutoff)
    assert past.height == past_after.height > 0
    for feature_id in feature_ids:
        left = past[feature_id].to_numpy()
        right = past_after[feature_id].to_numpy()
        assert np.allclose(left, right, equal_nan=True), (
            f"feature {feature_id} changed in the past after a future mutation"
        )


# ---------------------------------------------------------------------------
# 2. Prefix invariance
# ---------------------------------------------------------------------------


def test_prefix_invariance() -> None:
    """A prefix of the data yields the same feature rows as the full frame."""
    frame = make_bars(rows=150)
    feature_ids = list(F.preset_features("basic"))
    full = F.compute_features(frame, feature_ids, trim=True)

    cutoff = datetime(2024, 1, 1, 15, 0, tzinfo=UTC)
    prefix = frame.filter(pl.col("ts") <= cutoff)
    partial = F.compute_features(prefix, feature_ids, trim=True)

    expected = full.filter(pl.col("ts") <= cutoff)
    assert partial.height == expected.height > 0
    for feature_id in feature_ids:
        assert np.allclose(
            partial[feature_id].to_numpy(),
            expected[feature_id].to_numpy(),
            equal_nan=True,
        ), f"feature {feature_id} is not prefix-invariant"


def test_cross_sectional_features_need_two_pass() -> None:
    """Cross-sectional features are rejected by the single-pass expression builder."""
    with pytest.raises(ValidationError) as excinfo:
        F.feature_expressions(["xs_rank_ret_1"])
    assert excinfo.value.code == "feature_requires_two_pass"
    # ...but the full pipeline still produces them.
    frame = make_bars(rows=120)
    result = F.compute_features(frame, list(F.preset_features("portfolio")), trim=True)
    for feature_id in F.preset_features("portfolio"):
        assert result[feature_id].null_count() < result.height


# ---------------------------------------------------------------------------
# 3. Scalers fit on train rows only
# ---------------------------------------------------------------------------


def test_scaler_fits_on_train_rows_only() -> None:
    """The fitted centre must come from train indices, not the whole matrix."""
    rng = np.random.default_rng(5)
    matrix = rng.normal(size=(120, 3))
    matrix[80:] += 50.0  # a violent regime shift the scaler must NOT absorb
    train = np.arange(0, 60)
    state = SC.fit_for_fold(
        matrix=matrix,
        train_indices=train,
        feature_ids=["a", "b", "c"],
        fold="0",
        kind="standard",
        persist=False,
    )
    expected_centre = matrix[train].mean(axis=0)
    assert np.allclose(state.center, expected_centre)
    assert np.allclose(state.center, matrix.mean(axis=0)) is False
    SC.assert_fit_on_train(state.to_dict(), train_indices=train)
    # A fit recorded against all rows is rejected outright.
    with pytest.raises(ValidationError):
        state_all = SC.fit_for_fold(
            matrix=matrix,
            train_indices=train,
            feature_ids=["a", "b", "c"],
            fold="all",
            kind="standard",
            persist=False,
        )
        forged = {**state_all.to_dict(), "fit_policy": "all_rows"}
        SC.assert_fit_on_train(forged, train_indices=None)


def test_scaler_requires_explicit_train_indices() -> None:
    """An empty train slice is an error, never a silent all-row fit."""
    matrix = np.arange(30, dtype=float).reshape(10, 3)
    with pytest.raises(ValidationError):
        SC.fit_for_fold(
            matrix=matrix,
            train_indices=[],
            feature_ids=["a", "b", "c"],
            fold="0",
            persist=False,
        )


# ---------------------------------------------------------------------------
# 4. Purge/embargo leave no overlap
# ---------------------------------------------------------------------------


def test_folds_are_chronological_without_leakage() -> None:
    labels = F.compute_labels(make_bars(rows=200), horizon_bars=3)
    purge = PurgeRule.from_minutes(horizon_minutes=15, embargo_minutes=5)
    fold_set = S.make_folds(
        labels.select(["ts", "label_available_at"]),
        n_folds=3,
        purge=purge,
        test_fraction=0.2,
    )
    assert len(fold_set.folds) == 3
    for fold in fold_set.folds:
        S.assert_indices_disjoint(fold)
        S.assert_no_leakage(fold, purge=purge)
        assert fold.purged >= 0
        # the fold's train window ends before its validation window starts
        assert fold.train_end is not None and fold.validation_start is not None
        assert fold.train_end < fold.validation_start
    # the held-out tail is disjoint from every training index
    test_indices = set(int(index) for index in fold_set.test_indices)
    for fold in fold_set.folds:
        assert not test_indices.intersection(int(index) for index in fold.train_indices)
    # folds advance in time: later folds validate strictly later than earlier ones
    starts = [fold.validation_start for fold in fold_set.folds]
    assert starts == sorted(starts)
    assert len(set(starts)) == len(starts)


def test_purge_rule_drops_rows_near_the_boundary() -> None:
    """A longer purge horizon removes strictly more train rows.

    The two counters are different mechanisms and this test pins both:
    ``purged`` counts rows whose decision time falls inside the purge horizon,
    ``embargoed`` counts rows whose label window reaches into validation.
    """
    labels = F.compute_labels(make_bars(rows=120), horizon_bars=6)
    data = labels.select(["ts", "label_available_at"])

    def folds(horizon: int, embargo: int) -> Any:
        return S.make_folds(
            data,
            n_folds=2,
            purge=PurgeRule.from_minutes(horizon, embargo_minutes=embargo),
            test_fraction=0.2,
        )

    loose = folds(1, 0)
    strict = folds(60, 0)
    assert sum(fold.purged for fold in strict.folds) > sum(
        fold.purged for fold in loose.folds
    ), "a wider purge horizon must drop more training rows"
    assert sum(fold.n_train for fold in strict.folds) < sum(
        fold.n_train for fold in loose.folds
    )
    # Every fold still trains on something, and no fold leaks.
    for fold in strict.folds:
        assert fold.n_train > 0
        S.assert_no_leakage(fold, purge=PurgeRule.from_minutes(60, embargo_minutes=0))

    embargoed = folds(1, 60)
    assert all(fold.embargoed > 0 for fold in embargoed.folds), (
        "a 60-minute embargo with a 30-minute label horizon must exclude rows"
    )


def test_impossible_purge_fails_loudly() -> None:
    """When the purge horizon eats the whole train block, that is an error."""
    labels = F.compute_labels(make_bars(rows=120), horizon_bars=6)
    with pytest.raises(ValidationError) as excinfo:
        S.make_folds(
            labels.select(["ts", "label_available_at"]),
            n_folds=2,
            purge=PurgeRule.from_minutes(600, embargo_minutes=0),
            test_fraction=0.2,
        )
    assert excinfo.value.code == "empty_train_fold"


# ---------------------------------------------------------------------------
# 5. Graph label leak and cycles
# ---------------------------------------------------------------------------


def test_graph_presets_validate_and_isolate_labels() -> None:
    for preset in F.PRESETS:
        graph = G.preset_graph(preset)
        validation = G.validate_graph(graph)
        assert validation.ok, validation.to_dict()
        assert validation.label_isolated
        assert validation.feature_ids


def test_every_preset_is_registered_and_uses_known_features() -> None:
    """Composed presets must reference only registered feature ids."""
    registered = set(F.FEATURE_SPECS)
    for preset in F.PRESETS:
        ids = F.preset_features(preset)
        assert ids, preset
        assert set(ids) <= registered, (preset, set(ids) - registered)
    assert {"basic", "technical", "portfolio", "momentum"} <= set(F.PRESETS)
    assert F.catalog_entries("momentum")


def test_graph_detects_label_leak_as_error() -> None:
    """An edge from the Label node into the model input is a hard error."""
    graph = G.preset_graph("technical")
    label_node = next(node for node in graph.nodes if node.kind == "Label")
    payload = graph.to_dict()
    payload["edges"].append({"from": label_node.node_id, "to": "model_input"})
    leaked = G.FeatureGraph.from_dict(payload)
    validation = G.validate_graph(leaked)
    assert not validation.ok
    assert not validation.label_isolated
    codes = {issue.code for issue in validation.errors}
    assert "label_leak" in codes
    with pytest.raises(TraiderError):
        G.assert_graph_ok(leaked)


def test_graph_detects_cycles() -> None:
    graph = G.preset_graph("basic")
    payload = graph.to_dict()
    # Close a loop along the observation path: normalize -> assemble and back.
    payload["edges"].append({"from": "assemble", "to": "normalize"})
    cyclic = G.FeatureGraph.from_dict(payload)
    validation = G.validate_graph(cyclic)
    assert not validation.ok
    assert any(issue.code == "cycle_detected" for issue in validation.errors)
    # A graph with a cycle must not be executable either.
    with pytest.raises(TraiderError):
        G.assert_graph_ok(cyclic)


def test_graph_reports_unknown_kind_and_missing_warmup() -> None:
    graph = G.preset_graph("basic")
    payload = graph.to_dict()
    payload["nodes"].append(
        {"node_id": "mystery", "kind": "not_a_node_kind", "label": "?", "params": {}}
    )
    for node in payload["nodes"]:
        if node["kind"] == "Indicators":
            node["warmup"] = None
            break
    broken = G.FeatureGraph.from_dict(payload)
    validation = G.validate_graph(broken)
    codes = {issue.code for issue in validation.errors}
    assert "unknown_node_type" in codes
    assert "missing_warmup" in codes


# ---------------------------------------------------------------------------
# 6. Cache parity
# ---------------------------------------------------------------------------


def test_cache_returns_identical_payload_without_rebuilding() -> None:
    """A second identical build must be a cache hit with byte-identical data."""
    frame = make_bars(rows=140)
    graph = G.preset_graph("technical")
    calls = {"count": 0}

    def builder() -> dict[str, object]:
        calls["count"] += 1
        observations = F.compute_features(
            frame, list(F.preset_features("technical")), trim=True
        )
        return {
            "columns": list(observations.columns),
            "rows": observations.height,
            "checksum": G.frame_hash(observations),
            "closes": [float(value) for value in observations["close"].to_list()[:20]],
        }

    key = CacheKey(
        dataset_hash=G.frame_hash(frame),
        level="feature",
        graph_hash=G.graph_hash(graph),
        revision_policy="rev1",
        cutoff="2024-01-02T00:00:00Z",
        calendar="moex",
        universe_policy="all",
        impl_version=F.FEATURES_IMPL_VERSION,
        fold="",
        dtype="float64",
        horizon=3,
    )
    cache = get_artifact_cache()
    first, first_hit = cache.get_or_build(key, builder, suffix=".json")
    second, second_hit = cache.get_or_build(key, builder, suffix=".json")
    assert first_hit is False
    assert second_hit is True
    assert calls["count"] == 1, "the builder ran more than once for one key"
    assert second == first
    assert first["columns"] == second["columns"]


def test_cache_misses_when_graph_changes() -> None:
    frame = make_bars(rows=120)
    calls = {"count": 0}

    def builder() -> dict[str, object]:
        calls["count"] += 1
        return {"value": calls["count"]}

    def key_for(preset: str) -> CacheKey:
        return CacheKey(
            dataset_hash=G.frame_hash(frame),
            level="feature",
            graph_hash=G.graph_hash(G.preset_graph(preset)),
            revision_policy="rev1",
            cutoff="2024-01-02T00:00:00Z",
            calendar="moex",
            universe_policy="all",
            impl_version=F.FEATURES_IMPL_VERSION,
            fold="",
            dtype="float64",
            horizon=3,
        )

    cache = get_artifact_cache()
    cache.get_or_build(key_for("basic"), builder, suffix=".json")
    _payload, hit = cache.get_or_build(key_for("technical"), builder, suffix=".json")
    assert hit is False, "a different graph hash must not reuse the artifact"
    assert calls["count"] == 2


def test_graph_compute_is_cache_parity() -> None:
    """``compute_graph`` returns the same frame on a cache hit."""
    frame = make_bars(rows=150)
    graph = G.preset_graph("technical")
    dataset_hash = G.frame_hash(frame)
    first = G.compute_graph(
        frame, graph, dataset_hash=dataset_hash, horizon=3, use_cache=True
    )
    second = G.compute_graph(
        frame, graph, dataset_hash=dataset_hash, horizon=3, use_cache=True
    )
    assert first.equals(second)
    stats = get_artifact_cache().stats_dict()
    assert stats["session"]["hits"] >= 1


# ---------------------------------------------------------------------------
# 7. Ridge baseline metrics are finite
# ---------------------------------------------------------------------------


def test_ridge_baseline_produces_finite_comparable_metrics() -> None:
    rng = np.random.default_rng(17)
    matrix = rng.normal(size=(200, 4))
    weights = np.array([0.5, -0.3, 0.2, 0.0])
    labels = matrix @ weights + rng.normal(scale=0.01, size=200)
    model = B.RidgeModel(alpha=1.0).fit(
        matrix, labels, indices=np.arange(150), feature_ids=["a", "b", "c", "d"]
    )
    predictions = model.predict(matrix)
    assert predictions.shape == (200,)
    assert np.all(np.isfinite(predictions))
    r2 = float(model.diagnostics.get("r2_train", 0.0))
    assert r2 > 0.8
    assert np.isfinite(B.spearman(predictions[150:], labels[150:]))


def test_backtest_metrics_are_finite_and_money_is_exact() -> None:
    frame = make_bars(rows=120)
    panel = _panel_from(frame)
    weights = np.full_like(panel.prices, 1.0 / panel.prices.shape[1])
    weights = np.nan_to_num(weights)
    costs = BT.CostModel(commission_bps=5.0, slippage_bps=2.0)
    result = BT.simulate_portfolio(
        {},
        BT.lot_round_weights(weights, panel.prices, 1_000_000.0, panel.lots),
        prices=panel.prices,
        available=panel.available,
        decision_mask=np.ones(panel.prices.shape[0], dtype=bool),
        instrument_ids=panel.instrument_ids,
        lots=panel.lots,
        costs=costs,
    )
    metrics = result.metrics
    for key in ("net_pnl_pct", "max_drawdown", "turnover", "fill_rate"):
        assert np.isfinite(float(metrics[key]))
    # money is an exact decimal string, never a float
    assert isinstance(metrics["net_pnl"], str)
    assert isinstance(metrics["final_equity"], str)
    assert metrics["final_equity"].count(".") == 1
    assert int(metrics["steps"]) == panel.prices.shape[0]


def _panel_from(frame: pl.DataFrame):
    """Build a minimal panel without going through the trainer's loader."""
    from traider.research.trainer import build_panel

    return build_panel(
        frame,
        feature_ids=list(F.preset_features("basic")),
        horizon_bars=3,
        graph=None,
    )


# ---------------------------------------------------------------------------
# 8. RL algorithms are implemented, and every planner reachable
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("algorithm_id", ["PPO", "SAC", "TD3"])
def test_rl_algorithms_are_available_and_have_adapters(algorithm_id: str) -> None:
    """PPO/SAC/TD3 are implemented; the adapter resolves to a real SB3 class."""
    spec = get_algorithm(algorithm_id)
    assert spec is not None
    assert spec.status == "available"
    assert spec.family == "rl"
    assert spec.task == "portfolio"
    assert spec.artifact_format == "sb3-zip"

    from traider.research import rl

    assert algorithm_id in rl.SUPPORTED_RL
    adapter = rl._adapter_for(algorithm_id)
    assert adapter.algorithm_id == algorithm_id
    algorithm, defaults = rl._sb3_algorithm(algorithm_id)
    assert algorithm.__name__ == algorithm_id
    assert defaults, "adapter must ship conservative defaults"


def test_unknown_rl_algorithm_is_refused() -> None:
    from traider.research import rl

    with pytest.raises(ValidationError) as excinfo:
        rl._adapter_for("DreamerV3")
    assert excinfo.value.code == "unknown_rl_algorithm"


def test_rl_catalog_separates_intervals_from_horizons() -> None:
    """A 10-minute observation interval is not a 10-day forecast horizon."""
    spec = get_algorithm("PPO")
    assert spec is not None
    assert 10 in spec.observation_intervals
    assert 10 in spec.prediction_horizons
    assert spec.input_schema and spec.output_schema
    payload = spec.to_dict()
    assert payload["observation_intervals"] == list(spec.observation_intervals)
    assert payload["prediction_horizons"] == list(spec.prediction_horizons)
    assert any(item["name"] == "total_timesteps" for item in payload["param_schema"])


def test_ppo_is_available_but_requires_its_dependency() -> None:
    """PPO is implemented; without the RL extra the refusal names the package."""
    from traider.research import gbdt, rl

    report = gbdt.dependency_report()
    spec = get_algorithm("PPO")
    assert spec is not None and spec.status == "available"
    missing = [module for module in spec.requires if not report.get(module, False)]
    if not missing:
        pytest.skip("RL extra is installed: the refusal path cannot be exercised")
    with pytest.raises(ProviderUnavailableError) as excinfo:
        rl.require_rl_dependencies("PPO")
    assert excinfo.value.code == "dependency_missing"
    assert excinfo.value.details["missing"] == missing


# ---------------------------------------------------------------------------
# Extras: preflight and replay keep their promises
# ---------------------------------------------------------------------------


def test_preflight_reports_blocking_errors_and_is_deterministic() -> None:
    from traider.research.preflight import DatasetFacts, run_preflight

    facts = DatasetFacts(
        manifest_id="ds-test",
        dataset_hash="hash",
        instrument_count=8,
        bar_count=4000,
        min_bars_per_instrument=400,
        coverage_ratio=0.95,
        interval_min=5,
    )
    ready = run_preflight(
        dataset=facts,
        algorithm_ids=["Ridge", "Momentum"],
        preset="technical",
    )
    assert ready.ready, [issue.code for issue in ready.errors]
    again = run_preflight(
        dataset=facts,
        algorithm_ids=["Ridge", "Momentum"],
        preset="technical",
    )
    assert again.config_hash == ready.config_hash

    blocked = run_preflight(dataset=facts, algorithm_ids=["FourierOracle"], preset="technical")
    assert not blocked.ready
    assert any(issue.code == "unknown_algorithm" for issue in blocked.errors)


def test_replay_never_reveals_future_bars() -> None:
    """``visible_bars`` filters on ``available_at`` and reports what it hid."""
    from traider.research import replay as R

    start = datetime(2024, 1, 1, 7, 0, tzinfo=UTC)
    end = datetime(2024, 1, 1, 9, 0, tzinfo=UTC)
    session = R.create_session(
        manifest_id="ds-replay",
        start=start.isoformat(),
        end=end.isoformat(),
        interval_min=5,
        instrument_ids=["SBER"],
    )
    frame = make_bars(instruments=("SBER",), rows=24)
    initial = R.visible_bars(session, frame)
    assert initial["count"] == 0
    assert initial["withheld"] > 0

    R.control(session.session_id, action="step")
    stepped = R.get_session(session.session_id)
    visible = R.visible_bars(stepped, frame)
    assert visible["count"] >= 1
    for row in visible["rows"]:
        assert row["available_at"] <= stepped.virtual_clock
    with pytest.raises(ValidationError) as excinfo:
        R.assert_no_future(stepped, [{"available_at": "2030-01-01T00:00:00Z"}])
    assert excinfo.value.code == "replay_future_leak"


def test_replay_control_rejects_illegal_transitions() -> None:
    from traider.research import replay as R

    session = R.create_session(
        manifest_id="ds-replay",
        start="2024-01-01T07:00:00Z",
        end="2024-01-01T09:00:00Z",
    )
    with pytest.raises(TraiderError):
        R.control(session.session_id, action="pause")  # not playing yet
    with pytest.raises(ValidationError):
        R.control(session.session_id, action="warp")  # unknown transport action
    with pytest.raises(ValidationError):
        R.control(session.session_id, action="speed", speed=99.0)


def test_research_never_imports_routers() -> None:
    """The research layer must not depend on the HTTP layer."""
    import traider.research as research

    package_dir = Path(research.__file__).parent
    offenders: list[str] = []
    for path in package_dir.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith(("from ..routers", "import ..routers", "from traider.routers")):
                offenders.append(f"{path.name}: {stripped}")
    assert not offenders, f"research must not import routers: {offenders}"


def test_trainer_registers_the_training_handler() -> None:
    """Importing ``traider.research`` wires the ``train_experiment`` job."""
    from traider.jobs import get_handler

    from traider.research import _register_handlers

    _register_handlers()
    handler = get_handler("train_experiment")
    assert handler is not None
    assert handler.__name__ == "run_training"


@pytest.mark.parametrize(
    ("kind", "handler_name"),
    [
        ("train_experiment", "run_training"),
        ("rl_train", "run_rl_training"),
        ("feature_warmup", "run_feature_warmup"),
        ("replay_session", "run_replay_job"),
        ("simulate", "run_simulate_job"),
    ],
)
def test_every_research_job_kind_has_a_real_handler(kind: str, handler_name: str) -> None:
    """No research job kind may be declared without a handler behind it.

    The handler registry is process-global, and other suites deliberately install
    stub handlers for their own purposes. Re-running the research registration
    first keeps this assertion exact (function name and owning module) without
    making the test depend on file collection order.
    """
    from traider.jobs import get_handler

    import traider.research as research
    from traider.research import _register_handlers

    assert kind in research.RESEARCH_JOB_KINDS
    _register_handlers()
    handler = get_handler(kind)
    assert handler.__name__ == handler_name
    assert handler.__module__.startswith("traider.research.")


def test_replay_job_is_a_noop_unless_playing() -> None:
    """A job tick must never start playback or move a stopped clock."""
    from traider.research import replay as R

    session = R.create_session(
        manifest_id="ds-replay",
        start="2024-01-01T07:00:00Z",
        end="2024-01-01T09:00:00Z",
    )

    class Ctx:
        request = {"session_id": session.session_id, "ticks": 3}

        def progress(self, *_args: object, **_kwargs: object) -> None:
            return None

        def check_cancelled(self) -> None:
            return None

    idle = R.run_replay_job(Ctx())
    assert idle["advanced"] is False
    assert idle["reason"] == "not_playing"
    assert idle["session"]["clock"] == "2024-01-01T07:00:00Z"

    R.control(session.session_id, action="play")
    moved = R.run_replay_job(Ctx())
    assert moved["advanced"] is True
    assert moved["session"]["clock"] == "2024-01-01T07:15:00Z"

    R.control(session.session_id, action="stop")
    frozen = R.run_replay_job(Ctx())
    assert frozen["advanced"] is False
    assert frozen["reason"] == "replay_stopped"
    assert frozen["session"]["clock"] == moved["session"]["clock"]
