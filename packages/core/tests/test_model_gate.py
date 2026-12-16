"""Promotion gate: an RL artifact must be judged by what it actually is.

A portfolio policy is stored as a loadable SB3 archive, not as a JSON
checkpoint. The gate used to compare ``checkpoint_kind`` with ``"exact"`` and
therefore told the operator that an RL model "requires retraining" — which is
false, since the trainer reloads the archive and predicts from it. These tests
pin the corrected semantics.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from traider.db import get_databases


def _insert_model(*, model_id: str, checkpoint_kind: str, checkpoint: dict) -> None:
    db = get_databases().models
    db.execute(
        """
        INSERT INTO models(model_id, experiment_id, name, algorithm, dataset, status, metrics,
                           config, checkpoint, checkpoint_kind, created_at, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            model_id,
            "exp-gate",
            "gate test",
            "PPO",
            "ds-gate",
            "candidate",
            json.dumps(
                {
                    "cv": {
                        "fold_count": 3,
                        "max_drawdown_worst": -0.12,
                    },
                    "test": {"available": True, "metrics": {"net_pnl_pct": 0.03}},
                    "benchmarks": {},
                }
            ),
            "{}",
            json.dumps(checkpoint),
            checkpoint_kind,
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:00Z",
        ),
    )


def test_inference_artifact_is_accepted_by_the_gate(client: TestClient) -> None:
    _insert_model(
        model_id="mdl_gate_rl",
        checkpoint_kind="inference_artifact",
        checkpoint={
            "algorithm": "PPO",
            "checksum": "a" * 64,
            "load_check": {"loaded": True, "action": [0.1, 0.2]},
        },
    )
    response = client.post("/api/models/mdl_gate_rl/validate")
    assert response.status_code == 200
    body = response.json()
    assert body["passed"] is True
    checkpoint = next(item for item in body["checks"] if item["name"] == "checkpoint")
    assert checkpoint["passed"] is True
    assert "переобучения" not in checkpoint["detail"]
    assert not any("переобучения" in warning for warning in body["warnings"])


def test_artifact_that_did_not_load_blocks_promotion(client: TestClient) -> None:
    _insert_model(
        model_id="mdl_gate_broken",
        checkpoint_kind="inference_artifact",
        checkpoint={"algorithm": "SAC", "checksum": "b" * 64, "load_check": {"loaded": False}},
    )
    response = client.post("/api/models/mdl_gate_broken/validate")
    assert response.status_code == 200
    body = response.json()
    assert body["passed"] is False
    assert any("загрузк" in blocker.lower() for blocker in body["blockers"])


def test_warm_restart_still_warns_about_retraining(client: TestClient) -> None:
    _insert_model(
        model_id="mdl_gate_warm",
        checkpoint_kind="warm_restart",
        checkpoint={"kind": "warm_restart", "algorithm": "LightGBM"},
    )
    response = client.post("/api/models/mdl_gate_warm/validate")
    assert response.status_code == 200
    body = response.json()
    checkpoint = next(item for item in body["checks"] if item["name"] == "checkpoint")
    assert checkpoint["passed"] is False
    assert any("переобучения" in warning for warning in body["warnings"])


def test_rl_drawdown_uses_the_worst_fold(client: TestClient) -> None:
    _insert_model(
        model_id="mdl_gate_dd",
        checkpoint_kind="inference_artifact",
        checkpoint={"load_check": {"loaded": True}},
    )
    response = client.post("/api/models/mdl_gate_dd/validate")
    body = response.json()
    drawdown = next(item for item in body["checks"] if item["name"] == "max_drawdown")
    assert "-12.00%" in drawdown["detail"]
    assert drawdown["passed"] is True
