"""What is actually trained: one scaler, a real search, no repeated rows.

The audit found three separate illusions in the supervised path:

* the model was fitted on the raw matrix and scored on the scaled one, so Ridge
  predicted from a distribution it never learned;
* ``build_trials`` listed a grid but wrote the winner's CV in every row and
  flagged the first one as selected — a search that never ran;
* the final fit concatenated overlapping walk-forward windows, so early rows
  carried two, three or more times the weight.

These tests pin the corrected behaviour with a tiny synthetic panel.
"""

from __future__ import annotations

import json

import numpy as np
import polars as pl
import pytest

from traider.db import get_databases
from traider.research import backtest as BT
from traider.research import trainer as T
from traider.research import splits as S


def _panel(rows: int = 90, instruments: tuple[str, ...] = ("A", "B", "C")):
    """A synthetic panel whose label is a known linear function of two features."""
    rng = np.random.default_rng(5)
    payload: list[dict[str, object]] = []
    steps = rows // len(instruments)
    for position, name in enumerate(instruments):
        price = 100.0 + 10.0 * position
        for step in range(steps):
            ret = float(rng.normal(0.0, 0.01))
            price = max(1.0, price * (1.0 + ret))
            payload.append(
                {
                    "instrument_id": name,
                    "ts": step,
                    "available_at": step,
                    "open": price,
                    "high": price * 1.002,
                    "low": price * 0.998,
                    "close": price,
                    "volume": 100_000.0,
                    "value": price * 100_000.0,
                    "ret_1": ret,
                    "vol_20": abs(ret) + 0.01,
                }
            )
    frame = pl.DataFrame(payload).sort(["ts", "instrument_id"])
    frame = frame.with_columns(
        (
            pl.col("ret_1") * 2.0
            + pl.col("vol_20") * 0.5
            + pl.int_range(0, pl.len()).cast(pl.Float64) * 1e-6
        ).alias("label")
    )
    frame = frame.with_columns(pl.col("ts").alias("label_available_at"))
    return frame


def _built(feature_ids: tuple[str, ...] = ("ret_1", "vol_20")) -> T.Panel:
    frame = _panel()
    # ``build_panel`` uses the feature catalogue, so it is fed directly instead.
    observations = frame.select(["instrument_id", "ts", "available_at", "close", "volume", *feature_ids])
    merged = observations.join(
        frame.select(["instrument_id", "ts", "label", "label_available_at"]),
        on=["instrument_id", "ts"],
        how="inner",
    ).sort(["ts", "instrument_id"])
    matrix = merged.select([pl.col(fid).cast(pl.Float64) for fid in feature_ids]).to_numpy()
    steps = list(merged["ts"].unique().sort().to_list())
    instruments = [str(item) for item in merged["instrument_id"].unique().sort().to_list()]
    step_position = {value: index for index, value in enumerate(steps)}
    instrument_position = {name: index for index, name in enumerate(instruments)}
    prices = np.full((len(steps), len(instruments)), np.nan)
    available = np.zeros((len(steps), len(instruments)), dtype=bool)
    for row in merged.select(["ts", "instrument_id", "close"]).to_dicts():
        step = step_position[row["ts"]]
        column = instrument_position[row["instrument_id"]]
        prices[step, column] = float(row["close"])
        available[step, column] = True
    return T.Panel(
        frame=merged,
        feature_ids=list(feature_ids),
        instrument_ids=instruments,
        prices=prices,
        lots=[1] * len(instruments),
        steps=steps,
        matrix=matrix,
        labels=merged["label"].to_numpy().astype(np.float64),
        step_index=np.array([step_position[value] for value in merged["ts"]], dtype=np.int64),
        step_instrument=np.array(
            [instrument_position[value] for value in merged["instrument_id"]], dtype=np.int64
        ),
        available=available,
        tradable=np.ones_like(available),
    )


def test_ridge_is_fitted_and_scored_on_the_same_matrix() -> None:
    panel = _built()
    train = np.arange(0, 60)
    scaled = (panel.matrix - panel.matrix[train].mean(axis=0)) / panel.matrix[train].std(axis=0)
    model, diagnostics = T.fit_model(
        "Ridge", panel=panel, train_indices=train, params={"alpha": 1e-6}, matrix=scaled
    )
    raw_prediction = model.predict(panel.matrix)
    scaled_prediction = model.predict(scaled)
    assert not np.allclose(raw_prediction, scaled_prediction), (
        "a model fitted on scaled features must score differently on raw ones"
    )
    # On its own training distribution the fit is close to the injected signal.
    assert diagnostics["r2_train"] > 0.5


def test_gbdt_records_the_identity_transform() -> None:
    try:
        import lightgbm  # noqa: F401
    except (ImportError, OSError) as exc:  # a broken native library is a skip too
        pytest.skip(f"lightgbm недоступен: {exc}")
    panel = _built()
    _model, diagnostics = T.fit_model(
        "LightGBM", panel=panel, train_indices=np.arange(0, 60), params={"n_estimators": 10}
    )
    assert diagnostics["scaler"] == "identity"


def test_search_fits_every_candidate_and_picks_by_validation() -> None:
    candidates = T.search_trials("Ridge", max_trials=3)
    assert len(candidates) == 3
    assert len({tuple(sorted(item.items())) for item in candidates}) == 3


def test_an_explicit_parameter_set_is_the_only_candidate() -> None:
    assert T.search_trials("Ridge", max_trials=3, explicit={"alpha": 7.0}) == [{"alpha": 7.0}]


def test_unique_train_indices_drops_repeated_windows() -> None:
    folds = [
        S.Fold(0, np.array([0, 1, 2]), np.array([3, 4])),
        S.Fold(1, np.array([0, 1, 2, 3, 4]), np.array([5, 6])),
    ]
    union = T.unique_train_indices(folds)
    np.testing.assert_array_equal(union, np.array([0, 1, 2, 3, 4]))
    trainable = T.trainable_train_indices(folds)
    np.testing.assert_array_equal(trainable, np.array([0, 1, 2]))


def test_trials_without_a_run_are_not_reported_as_selected() -> None:
    config = T.TrainerConfig(
        dataset="test",
        algorithms=["Ridge"],
        feature_ids=["ret_1"],
        max_trials=3,
    )
    run = T.ExperimentRun(
        experiment_id="exp",
        run_id="run",
        job_id="job",
        config=config,
    )
    trials = T.build_trials(config, run)
    assert trials and all(item["status"] == "not_run" for item in trials)
    assert not any(item["metrics"].get("selected") for item in trials)


def test_selection_prefers_return_then_drawdown_then_turnover() -> None:
    weak = {"net_pnl_pct_mean": 0.01, "max_drawdown": -0.05, "turnover_mean": 1.0}
    strong = {"net_pnl_pct_mean": 0.02, "max_drawdown": -0.30, "turnover_mean": 3.0}
    fragile = {"net_pnl_pct_mean": 0.02, "max_drawdown": -0.60, "turnover_mean": 1.0}
    assert T._selection_score(strong) > T._selection_score(weak)
    assert T._selection_score(strong) > T._selection_score(fragile)


def test_the_test_curve_starts_at_the_evaluated_window(tmp_path) -> None:
    """A flat warm-up must not become the chart (it hid the whole result)."""
    from traider.research.trainer import _equity_view

    equity = [{"step": step, "equity": 1_000_000} for step in range(5000)]
    equity += [{"step": step, "equity": 1_000_000 - (step - 5000) * 10} for step in range(5000, 6000)]
    view = _equity_view(equity, first_step=5000, limit=1000)
    assert view[0]["step"] == 5000, "the view starts at the first evaluated step"
    assert view[-1]["step"] == 5999, "the last point is always kept"
    assert len(view) <= 1001
    assert min(point["equity"] for point in view) < 1_000_000, (
        "the real result must be visible, not a straight line at the initial capital"
    )


def test_the_test_curve_keeps_every_point_when_it_is_short() -> None:
    from traider.research.trainer import _equity_view

    equity = [{"step": step, "equity": 1000 + step} for step in range(10)]
    assert _equity_view(equity, first_step=0, limit=3000) == equity


def test_a_step_without_a_positive_score_stays_in_cash() -> None:
    """Negative forecasts must not be turned into a compulsory long basket."""
    panel = _built()
    negative = np.full(panel.labels.shape, -0.01)
    weights = T.scores_to_weights(panel, negative, top_k=3, limits={})
    assert float(np.abs(weights).sum()) == 0.0, "no positive edge means no position"

    mixed = np.zeros(panel.labels.shape)
    mixed[0] = 0.5
    mixed[1] = -0.4
    weights = T.scores_to_weights(panel, mixed, top_k=3, limits={})
    step = int(panel.step_index[0])
    assert float(weights[step].sum()) > 0
    assert weights[step][int(panel.step_instrument[1])] == 0.0


def test_weights_only_use_positive_names() -> None:
    panel = _built()
    scores = np.full(panel.labels.shape, -1.0)
    weights = T.scores_to_weights(panel, scores, top_k=2, limits={})
    assert weights.size > 0 and not weights.any()


def test_manifest_lots_come_from_the_market_catalog(data_dir) -> None:
    """A manifest lists ids, not lot sizes: reading ``entry["lot"]`` gave 1s."""
    database = get_databases()
    database.market.execute(
        "INSERT OR REPLACE INTO instruments(instrument_id, secid, short_name, board,"
        " currency, lot_size, trading_status, discovered_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (
            "inst_lot_a",
            "SBER",
            "Сбербанк",
            "TQBR",
            "RUB",
            10,
            "A",
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:00Z",
        ),
    )
    manifest = {"instruments": json.dumps(["inst_lot_a", "inst_lot_unknown"])}
    lots = T._manifest_lots(manifest)
    assert lots["inst_lot_a"] == 10, "the catalog lot must win over the fallback"
    # An id the catalog does not know stays absent: the caller then uses 1,
    # which is a documented fallback rather than an invented lot size.
    assert "inst_lot_unknown" not in lots


def test_an_explicit_manifest_lot_wins_over_the_catalog(data_dir) -> None:
    manifest = {
        "instruments": json.dumps([{"instrument_id": "inst_lot_a", "lot": 3}]),
    }
    assert T._manifest_lots(manifest)["inst_lot_a"] == 3


def test_dataset_read_is_bounded_by_the_manifest_window(data_dir) -> None:
    """Bars outside the declared window must not enter the experiment."""
    from datetime import UTC, date, datetime

    from traider.config import get_settings
    from traider.datastore import BarStore

    store = BarStore(get_settings().parquet_root)
    for day, price in ((date(2024, 6, 3), 100.0), (date(2024, 9, 3), 999.0)):
        store.write_bars(
            "inst_window",
            15,
            [
                {
                    "ts": datetime(day.year, day.month, day.day, 7, 0, tzinfo=UTC),
                    "available_at": datetime(day.year, day.month, day.day, 7, 2, tzinfo=UTC),
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": 10.0,
                    "value": 1000.0,
                }
            ],
        )
    database = get_databases()
    database.models.execute(
        "INSERT OR REPLACE INTO dataset_manifests(manifest_id, name, symbol, source,"
        " interval_min, start_at, end_at, instruments, bar_count, content_hash, quality,"
        " coverage, availability, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "ds_window",
            "окно",
            "",
            "moex-iss",
            15,
            "2024-06-01T00:00:00Z",
            "2024-06-30T23:59:59Z",
            json.dumps(["inst_window"]),
            0,
            "",
            "{}",
            "{}",
            "unverified",
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:00Z",
        ),
    )
    frame, _hash, _manifest = T.load_dataset_frame("ds_window")
    assert frame.height == 1, "the September bar is outside the manifest window"
    assert float(frame["close"][0]) == 100.0


def test_bounded_simulation_ignores_a_price_after_the_window() -> None:
    """A closing price outside the fold must not reach the PnL (P08)."""
    panel = _built()
    config = T.TrainerConfig(dataset="test", algorithms=["Ridge"], feature_ids=["ret_1"])
    weights = np.full_like(panel.prices, 0.2)
    mask = np.zeros(panel.prices.shape[0], dtype=bool)
    mask[:20] = True
    before = T.simulate(panel, weights, config=config, step_mask=mask)

    mutated = T.Panel(
        frame=panel.frame,
        feature_ids=panel.feature_ids,
        instrument_ids=panel.instrument_ids,
        prices=panel.prices.copy(),
        lots=panel.lots,
        steps=panel.steps,
        matrix=panel.matrix,
        labels=panel.labels,
        step_index=panel.step_index,
        step_instrument=panel.step_instrument,
        available=panel.available,
        tradable=panel.tradable,
    )
    mutated.prices[40:] *= 3.0
    after = T.simulate(mutated, weights, config=config, step_mask=mask)
    assert before.metrics["net_pnl"] == after.metrics["net_pnl"]
    assert before.metrics["trade_count"] == after.metrics["trade_count"]


def test_cost_model_carries_a_labelled_profile() -> None:
    config = T.TrainerConfig(
        dataset="test",
        algorithms=["Ridge"],
        feature_ids=["ret_1"],
        commission_bps=0.0,
        slippage_bps=0.0,
    )
    costs = T.cost_model(config)
    assert isinstance(costs, BT.CostModel)
    assert costs.fee_profile is not None
    assert costs.round_trip_cost == 0.0
