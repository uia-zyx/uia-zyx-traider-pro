"""Tests for the renderers and horizon-validation surface (spec §11/§15).

Both endpoints are read-only and must never invent data:

* the renderer catalogue reports what exists;
* an unknown renderer is a structured 404, not an empty chart;
* the equity query returns the *measured* curve of a finished experiment and
  explains itself when the experiment has not produced one yet;
* horizon validation computes the same purge/embargo arithmetic the trainer
  uses and rejects a horizon outside the product grid.
"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from traider.db import get_databases


def test_renderer_catalogue_lists_real_renderers(client: TestClient) -> None:
    response = client.get("/api/renderers")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] >= 3
    ids = {item["renderer_id"] for item in body["items"]}
    assert {"equity", "drawdown", "candles"} <= ids
    for item in body["items"]:
        assert item["source"]
        assert item["fields"]


def test_renderer_schema_and_unknown_renderer(client: TestClient) -> None:
    ok = client.get("/api/renderers/equity/schema")
    assert ok.status_code == 200
    assert ok.json()["renderer_id"] == "equity"

    missing = client.get("/api/renderers/nope/schema")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "renderer_not_found"


def test_equity_query_requires_a_reference(client: TestClient) -> None:
    response = client.post("/api/renderers/equity/query", json={})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "missing_experiment_reference"


def test_equity_query_unknown_experiment(client: TestClient) -> None:
    response = client.post(
        "/api/renderers/equity/query", json={"experiment_id": "exp_missing"}
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "experiment_not_found"


def test_equity_query_returns_measured_curve(client: TestClient) -> None:
    models = get_databases().models
    models.execute(
        """
        INSERT INTO experiments(experiment_id, job_id, dataset, algorithm, status, config,
                                preflight, metrics, equity, folds, cache_stats, created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "exp_finished",
            "job_finished",
            "ds_1",
            "Ridge",
            "succeeded",
            "{}",
            "{}",
            json.dumps({"net_pnl_pct": {"mean": -0.02}, "trade_count": 12}),
            json.dumps(
                [
                    {"step": 0, "equity": 1000000.0, "drawdown": 0.0},
                    {"step": 1, "equity": 998000.0, "drawdown": -0.002},
                ]
            ),
            "[]",
            "{}",
            "2024-05-01T10:00:00Z",
        ),
    )

    response = client.post(
        "/api/renderers/equity/query", json={"job_id": "job_finished"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["experiment_id"] == "exp_finished"
    assert body["returned"] == 2
    assert body["points"][1]["equity"] == 998000.0
    assert body["metrics"]["trade_count"] == 12


def test_equity_query_reports_running_experiment_honestly(client: TestClient) -> None:
    models = get_databases().models
    models.execute(
        """
        INSERT INTO experiments(experiment_id, job_id, dataset, algorithm, status, config,
                                preflight, metrics, equity, folds, cache_stats, created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "exp_running",
            "job_running",
            "ds_1",
            "Ridge",
            "running",
            "{}",
            "{}",
            "{}",
            "[]",
            "[]",
            "{}",
            "2024-05-01T10:00:00Z",
        ),
    )
    response = client.post(
        "/api/renderers/equity/query", json={"experiment_id": "exp_running"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is False
    assert "running" in body["reason"]
    assert body["points"] == []


def test_horizon_validate_computes_purge_and_embargo(client: TestClient) -> None:
    response = client.post(
        "/api/horizons/validate",
        json={"interval_min": 5, "horizon_min": 30, "embargo_bars": 2, "n_folds": 4},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["horizon_bars"] == 6
    assert body["purge_minutes"] == 30.0
    assert body["embargo_minutes"] == 10.0
    assert body["supported"] is True
    assert body["supported_horizons"] == [5, 15, 30, 60, 120, 180, 360]


def test_horizon_validate_flags_off_grid_horizon(client: TestClient) -> None:
    response = client.post(
        "/api/horizons/validate", json={"interval_min": 5, "horizon_min": 45}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["supported"] is False
    assert body["ok"] is True, "an off-grid horizon is a warning, not a hard blocker"
    assert any("вне сетки" in warning for warning in body["warnings"])


def test_horizon_validate_rejects_misaligned_horizon(client: TestClient) -> None:
    response = client.post(
        "/api/horizons/validate", json={"interval_min": 5, "horizon_min": 32}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "horizon_not_aligned"


def test_horizon_validate_requires_a_horizon(client: TestClient) -> None:
    response = client.post("/api/horizons/validate", json={"interval_min": 5})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "missing_horizon"


def test_horizon_validate_with_dataset_reports_folds(client: TestClient) -> None:
    models = get_databases().models
    models.execute(
        """
        INSERT INTO dataset_manifests(manifest_id, name, symbol, source, interval_min,
                                      instruments, bar_count, content_hash, quality, coverage,
                                      availability, created_at, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "ds_horizon",
            "horizon test",
            "",
            "moex-iss",
            5,
            "[]",
            500,
            "hash",
            "{}",
            "{}",
            "verified",
            "2024-05-01T10:00:00Z",
            "2024-05-01T10:00:00Z",
        ),
    )
    from traider.research import trainer as tr

    original = tr.manifest_facts
    tr.manifest_facts = lambda manifest_id: {  # type: ignore[assignment]
        "manifest_id": manifest_id,
        "dataset_hash": "h",
        "instrument_count": 1,
        "bar_count": 500,
        "min_bars_per_instrument": 500,
    }
    try:
        response = client.post(
            "/api/horizons/validate",
            json={"interval_min": 5, "horizon_min": 30, "dataset": "ds_horizon", "n_folds": 3},
        )
    finally:
        tr.manifest_facts = original
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert len(body["folds"]) == 3
    assert all(fold["n_train"] > 0 for fold in body["folds"])
