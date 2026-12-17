"""End-to-end ``rl_train`` job: folds, artifact, holdout, persistence.

The unit tests prove the adapters work on arrays; this one proves the *job*
works on a dataset: the panel is loaded, folds are chronological, the artifact
is written and loadable, the holdout is evaluated once, and the experiment row
carries the metrics. It uses a synthetic in-memory dataset only because the
test must be offline.

Run::

    docker run --rm --network=none -e TRAIDER_DATA_DIR=/tmp/rl \
        -v "${PWD}:/src:ro" -e PYTHONPATH=/src/packages/core \
        -w /src/packages/core traider-python-deps:local \
        python -m pytest tests/test_rl_trainer.py -q
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl
import pytest

from traider.db import get_databases
from traider.research import backtest as BT
from traider.research import rl_trainer as RT
from traider.research import splits as S
from traider.research import trainer as T
from traider.research import features as F


def _dataset_frame(
    *, instruments: int = 3, steps: int = 120, interval_min: int = 5
) -> pl.DataFrame:
    """Deterministic multi-instrument bars with a real ``available_at``."""
    rng = np.random.default_rng(4)
    start = datetime(2024, 5, 6, 7, 0, tzinfo=UTC)
    rows: list[dict[str, object]] = []
    for index in range(instruments):
        price = 100.0 + index * 10
        series = price * np.exp(np.cumsum(rng.normal(0, 0.004, steps)))
        for step, close in enumerate(series):
            moment = start + timedelta(minutes=interval_min * step)
            rows.append(
                {
                    "instrument_id": f"i{index}",
                    "ts": moment,
                    "available_at": moment + timedelta(minutes=interval_min),
                    "open": float(close),
                    "high": float(close) * 1.002,
                    "low": float(close) * 0.998,
                    "close": float(close),
                    "volume": 100_000.0 + step,
                    "value": float(close) * (100_000.0 + step),
                    "interval_min": interval_min,
                }
            )
    return pl.DataFrame(rows)


def _panel() -> T.Panel:
    frame = _dataset_frame()
    return T.build_panel(
        frame,
        feature_ids=["ret_1", "vol_20", "rel_volume_20"],
        horizon_bars=2,
        graph=None,
        lots_by_instrument={"i0": 10, "i1": 1, "i2": 100},
    )


def test_dense_arrays_are_three_dimensional() -> None:
    panel = _panel()
    features, volumes = RT.dense_arrays(panel)
    assert features.ndim == 3
    assert features.shape[:2] == panel.prices.shape
    assert features.shape[2] == panel.matrix.shape[1]
    assert volumes is not None and volumes.shape == panel.prices.shape
    # A missing cell is zero *and* untradable, never a fabricated observation.
    assert np.all(np.isfinite(features))


def test_steps_of_maps_rows_to_dense_steps() -> None:
    panel = _panel()
    rows = np.array([0, 1, 2, 5], dtype=np.int64)
    steps = RT.steps_of(panel, rows)
    assert steps.tolist() == panel.step_index[rows].tolist()
    assert steps.max() < panel.prices.shape[0]
    assert RT.steps_of(panel, np.array([], dtype=np.int64)).size == 0


def test_dense_window_covers_the_fold_range() -> None:
    panel = _panel()
    features, volumes = RT.dense_arrays(panel)
    fold = S.make_folds(
        panel.frame.select(["ts", "instrument_id", "label_available_at"]),
        n_folds=2,
        purge=S.PurgeRule.from_minutes(10),
    ).folds[0]
    steps = RT.steps_of(panel, np.asarray(fold.train_indices))
    window = RT.window_of(panel, features, volumes, steps)
    assert window.n_steps >= 2
    assert window.features.shape[0] == window.n_steps
    assert window.prices.shape == window.available.shape == window.tradable.shape


def test_env_config_carries_lots_and_feature_width() -> None:
    panel = _panel()
    config = RT.config_from_request(
        {"dataset": "ds-test", "algorithm": "SAC", "preset": "technical"}
    )
    env_cfg = RT.env_config(config, panel)
    assert env_cfg.n_instruments == len(panel.instrument_ids)
    assert env_cfg.n_features == panel.matrix.shape[1]
    assert tuple(env_cfg.lots) == tuple(panel.lots)
    assert tuple(env_cfg.instrument_ids) == tuple(panel.instrument_ids)
    env = RT._env(
        RT.window_of(
            panel,
            *RT.dense_arrays(panel),
            np.arange(20),
        ),
        env_cfg,
    )
    observation, _info = env.reset(seed=1)
    assert observation.shape == (env_cfg.observation_size,)
    assert env.observation_space.contains(observation)


def test_benchmarks_use_the_shared_engine() -> None:
    panel = _panel()
    features, volumes = RT.dense_arrays(panel)
    steps = np.arange(10, 60)
    window = RT.window_of(panel, features, volumes, steps)
    config = RT.config_from_request(
        {"dataset": "ds-test", "algorithm": "PPO", "preset": "technical"}
    )
    benchmarks = RT._benchmarks(window, config=config, decision_steps=steps)
    # ``equal_buy_hold`` is part of the set: a policy that beats scheduled
    # rebalancing has still not been compared with a passive investor.
    assert set(benchmarks) == {"cash", "equal", "equal_buy_hold", "momentum"}
    for metrics in benchmarks.values():
        assert isinstance(metrics["final_equity"], str)
        assert np.isfinite(float(metrics["net_pnl_pct"]))
    assert float(benchmarks["cash"]["net_pnl_pct"]) == pytest.approx(0.0, abs=1e-9)
    assert int(benchmarks["equal_buy_hold"]["trade_count"]) <= 6


def test_rl_config_rejects_a_supervised_algorithm() -> None:
    from traider.errors import ValidationError

    with pytest.raises(ValidationError) as excinfo:
        RT.config_from_request({"dataset": "ds-1", "algorithm": "LightGBM"})
    assert excinfo.value.code == "not_rl_algorithm"
    assert "PPO" in excinfo.value.details["supported"]


def test_rl_training_job_produces_a_model_and_an_artifact(data_dir) -> None:
    """The whole job: panel → folds → policy → artifact → holdout → DB rows."""
    models = get_databases().models
    models.execute(
        """
        INSERT INTO dataset_manifests(manifest_id, name, symbol, source, interval_min,
                                      instruments, bar_count, content_hash, quality, coverage,
                                      availability, created_at, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "ds_rl",
            "rl test",
            "",
            "moex-iss",
            5,
            '["i0","i1","i2"]',
            360,
            "hash",
            "{}",
            "{}",
            "verified",
            "2024-05-06T07:00:00Z",
            "2024-05-06T07:00:00Z",
        ),
    )
    frame = _dataset_frame()

    original_loader = T.load_dataset_frame
    original_ensure = T._ensure_manifest_history
    T.load_dataset_frame = lambda manifest_id: (  # type: ignore[assignment]
        frame,
        "hash",
        {"interval_min": 5, "instruments": '["i0","i1","i2"]'},
    )
    T._ensure_manifest_history = lambda ctx, manifest_id: None  # type: ignore[assignment]

    class Ctx:
        job_id = "job-test"

        request = {
            "dataset": "ds_rl",
            "algorithm": "PPO",
            "preset": "technical",
            "n_folds": 2,
            "horizon_bars": 2,
            "total_timesteps": 256,
            "seeds": 1,
        }

        def progress(self, *_args, **_kwargs) -> None:
            return None

        def check_cancelled(self) -> None:
            return None

    try:
        result = RT.run_rl_training(Ctx())
    finally:
        T.load_dataset_frame = original_loader  # type: ignore[assignment]
        T._ensure_manifest_history = original_ensure  # type: ignore[assignment]

    import json
    points = result["test"]["equity"]
    assert points[0]["step"] == 0
    assert points[-1]["step"] == result["test"]["metrics"]["steps"]
    assert result["artifact"]["scaler"]["fitted_on"] == "train_only"
    assert result["algorithm"] == "PPO"
    assert result["cv"]["fold_count"] == 2
    assert result["test"]["available"] is True
    assert set(result["test"]["benchmarks"]) == {
        "cash",
        "equal",
        "equal_buy_hold",
        "momentum",
    }
    artifact = result["artifact"]
    assert artifact["format"] == "sb3-zip"
    assert len(artifact["checksum"]) == 64
    assert artifact["load_check"]["loaded"] is True

    models_row = models.query_one(
        "SELECT * FROM models WHERE experiment_id=?", (result["experiment_id"],)
    )
    assert models_row is not None
    assert models_row["algorithm"] == "PPO"
    assert models_row["checkpoint_kind"] == "inference_artifact"
    experiment = models.query_one(
        "SELECT * FROM experiments WHERE experiment_id=?", (result["experiment_id"],)
    )
    assert experiment is not None
    assert experiment["status"] == "succeeded"
    assert json.loads(experiment["equity"]) == points
    assert json.loads(experiment["metrics"])["benchmarks"] == result["test"]["benchmarks"]


def test_backtest_engine_reports_partial_fills() -> None:
    """The shared engine, not the RL env, owns partial-fill accounting."""
    prices = np.array([[100.0], [100.0], [100.0]])
    weights = np.ones((3, 1))
    result = BT.simulate_portfolio(
        {},
        weights,
        prices=prices,
        available=np.ones_like(prices, dtype=bool),
        decision_mask=np.ones(3, dtype=bool),
        instrument_ids=["i0"],
        lots=[1],
        costs=BT.CostModel(commission_bps=0, slippage_bps=0, max_participation=0.01),
        volumes=np.array([[1000.0], [1000.0], [1000.0]]),
    )
    assert result.metrics["partial_fills"] >= 1
    assert any(item["reason"] == "partial_fill" for item in result.skipped)


def test_feature_preset_exists_for_rl_jobs() -> None:
    assert "technical" in F.PRESETS
    assert F.preset_features("technical")
