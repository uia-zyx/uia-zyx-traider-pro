"""Tests for the provider dataset endpoint and job DTO serialisation.

These cover the defects found during the real end-to-end smoke:

* a job row carries internal columns that the strict public DTO rejected, so
  every ``GET /api/v1/jobs/{id}`` call failed with a validation error;
* there was no ``POST /api/providers/moex-iss/datasets`` entry point, so a
  dataset manifest could never be created from the UI;
* a finished sync never filled the manifest, leaving it ``preparing`` forever.

All tests are offline: the provider route is validated and the *submission* is
exercised without touching the network.
"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from traider.db import get_databases


def _seed_instrument(instrument_id: str = "inst_test", secid: str = "SBER",
                     board: str = "TQBR") -> None:
    market = get_databases().market
    market.execute(
        """
        INSERT INTO instruments(instrument_id, secid, board, short_name, lot_size, min_step,
                                currency, trading_status, discovered_at, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?)
        """,
        (
            instrument_id,
            secid,
            board,
            "Сбербанк",
            10,
            "0.01",
            "RUB",
            "T",
            "2024-01-01T00:00:00Z",
            "2024-01-01T00:00:00Z",
        ),
    )


def test_job_dto_accepts_manager_payload() -> None:
    """JobDto must accept every column the manager serialises."""
    from traider.routers.jobs import JobDto

    payload = {
        "job_id": "job_1",
        "kind": "data_sync",
        "status": "queued",
        "weight": "heavy",
        "priority": 100,
        "progress": 0.0,
        "stage": "queued",
        "message": "В очереди",
        "request": {},
        "result": None,
        "error": None,
        "created_at": "2024-01-01T00:00:00Z",
        "started_at": None,
        "finished_at": None,
        "heartbeat_at": None,
        "events_url": "/api/v1/jobs/job_1/events",
        "terminal": False,
        "attempts": 0,
        "idempotency_key": None,
        "resume_of": None,
        "cancelled": False,
        "owner_pid": 1,
        "request_id": "req",
        "schema_version": 1,
    }
    dto = JobDto(**payload)
    assert dto.job_id == "job_1"
    assert dto.cancelled is False


def test_provider_dataset_rejects_unknown_interval(client: TestClient) -> None:
    response = client.post(
        "/api/providers/moex-iss/datasets",
        json={"interval_min": 7, "start_at": "2024-05-01", "end_at": "2024-05-02"},
        headers={"Idempotency-Key": "k-bad-interval"},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "invalid_interval"


def test_provider_dataset_requires_idempotency_key(client: TestClient) -> None:
    _seed_instrument()
    response = client.post(
        "/api/providers/moex-iss/datasets",
        json={"interval_min": 5, "start_at": "2024-05-01", "end_at": "2024-05-02"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] in {"idempotency_key_required", "missing_idempotency_key"}


def test_provider_dataset_reports_empty_catalog(client: TestClient) -> None:
    response = client.post(
        "/api/providers/moex-iss/datasets",
        json={"interval_min": 5, "start_at": "2024-05-01", "end_at": "2024-05-02"},
        headers={"Idempotency-Key": "k-empty-catalog"},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "catalog_empty"
    assert body["error"]["details"]["action"] == "POST /api/v1/market/discovery"


def test_provider_dataset_rejects_inverted_window(client: TestClient) -> None:
    _seed_instrument()
    response = client.post(
        "/api/providers/moex-iss/datasets",
        json={"interval_min": 5, "start_at": "2024-05-10", "end_at": "2024-05-01"},
        headers={"Idempotency-Key": "k-inverted"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_window"


def test_provider_dataset_rejects_unknown_instrument(client: TestClient) -> None:
    _seed_instrument()
    response = client.post(
        "/api/providers/moex-iss/datasets",
        json={
            "instrument_ids": ["inst_missing"],
            "interval_min": 5,
            "start_at": "2024-05-01",
            "end_at": "2024-05-02",
        },
        headers={"Idempotency-Key": "k-unknown-instrument"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unknown_instruments"


def test_provider_dataset_creates_preparing_manifest(client: TestClient) -> None:
    """A submitted download creates a manifest that never claims bars yet."""
    _seed_instrument("inst_sber")
    response = client.post(
        "/api/providers/moex-iss/datasets",
        json={
            "instrument_ids": ["inst_sber"],
            "interval_min": 5,
            "start_at": "2024-05-01",
            "end_at": "2024-05-02",
            "name": "SBER test",
        },
        headers={"Idempotency-Key": "k-creates-manifest"},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["manifest_id"].startswith("ds_")
    assert body["status"] == "queued"
    assert body["interval_min"] == 5
    assert body["events_url"].endswith("/events")

    models = get_databases().models
    row = models.query_one(
        "SELECT * FROM dataset_manifests WHERE manifest_id=?", (body["manifest_id"],)
    )
    assert row is not None
    assert row["bar_count"] == 0
    assert row["availability"] == "unverified"
    assert json.loads(row["quality"])["status"] == "preparing"


def test_provider_dataset_replays_idempotent_request(client: TestClient) -> None:
    """The same Idempotency-Key must not enqueue a second download."""
    _seed_instrument("inst_sber")
    payload = {
        "instrument_ids": ["inst_sber"],
        "interval_min": 5,
        "start_at": "2024-05-01",
        "end_at": "2024-05-02",
    }
    first = client.post(
        "/api/providers/moex-iss/datasets",
        json=payload,
        headers={"Idempotency-Key": "k-replay"},
    )
    second = client.post(
        "/api/providers/moex-iss/datasets",
        json=payload,
        headers={"Idempotency-Key": "k-replay"},
    )
    assert first.status_code == second.status_code == 202
    assert first.json()["job_id"] == second.json()["job_id"]
    assert second.headers.get("Idempotent-Replayed") == "true"


def test_provider_dataset_rejects_unknown_board(client: TestClient) -> None:
    _seed_instrument()
    response = client.post(
        "/api/providers/moex-iss/datasets",
        json={
            "interval_min": 5,
            "start_at": "2024-05-01",
            "end_at": "2024-05-02",
            "board": "NOPE",
        },
        headers={"Idempotency-Key": "k-bad-board"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unknown_board"


def test_provider_dataset_rejects_unknown_mode(client: TestClient) -> None:
    _seed_instrument()
    response = client.post(
        "/api/providers/moex-iss/datasets",
        json={
            "interval_min": 5,
            "start_at": "2024-05-01",
            "end_at": "2024-05-02",
            "mode": "turbo",
        },
        headers={"Idempotency-Key": "k-bad-mode"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_mode"


def test_provider_dataset_board_selects_catalog_instruments(client: TestClient) -> None:
    """A board-scoped request filters the catalog instead of ignoring ``board``."""
    _seed_instrument("inst_sber")
    response = client.post(
        "/api/providers/moex-iss/datasets",
        json={
            "interval_min": 5,
            "start_at": "2024-05-01",
            "end_at": "2024-05-02",
            "board": "TQBR",
            "mode": "full",
        },
        headers={"Idempotency-Key": "k-board-scope"},
    )
    assert response.status_code == 202, response.text
    assert response.json()["instruments"] == 1

    jobs = get_databases().jobs
    job = jobs.query_one(
        "SELECT request FROM jobs WHERE job_id=?", (response.json()["job_id"],)
    )
    payload = json.loads(job["request"])
    assert payload["instrument_ids"] == ["inst_sber"]
    assert payload["force"] is True


def test_provider_dataset_rejects_instrument_from_other_board(client: TestClient) -> None:
    _seed_instrument("inst_tqbr")
    _seed_instrument("inst_other", secid="GAZP", board="TQBS")
    response = client.post(
        "/api/providers/moex-iss/datasets",
        json={
            "instrument_ids": ["inst_other"],
            "interval_min": 5,
            "start_at": "2024-05-01",
            "end_at": "2024-05-02",
            "board": "TQBR",
        },
        headers={"Idempotency-Key": "k-board-mismatch"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "instrument_board_mismatch"


def test_dataset_instruments_accepts_ui_page_size(client: TestClient) -> None:
    """The SPA asks for ``limit=500``; the router must accept it.

    The UI used to request 500 instruments while the router capped the page at
    200, so the instrument selector failed with a 422 on every dataset. The page
    cap is now 1000 (the MOEX TQBR catalog is ~514 instruments).
    """
    models = get_databases().models
    models.execute(
        """
        INSERT INTO dataset_manifests(manifest_id, name, symbol, source, interval_min,
                                      instruments, bar_count, content_hash, quality, coverage,
                                      availability, created_at, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "ds_limit",
            "limit test",
            "",
            "moex-iss",
            5,
            "[]",
            0,
            "",
            "{}",
            "{}",
            "unverified",
            "2024-05-01T10:00:00Z",
            "2024-05-01T10:00:00Z",
        ),
    )
    response = client.get("/api/datasets/ds_limit/instruments?limit=500")
    assert response.status_code == 200, response.text
    assert "items" in response.json()


def test_no_auth_required_for_approval_and_gc(client: TestClient) -> None:
    """The product has no login: governance calls work without any token.

    A single-user local service (API bound to 127.0.0.1) must not ask for a
    secret that a fresh install does not have. Cross-site mutation protection
    stays in place via the Origin check, which is not authentication.
    """
    models = get_databases().models
    models.execute(
        """
        INSERT INTO models(model_id, name, algorithm, dataset, status, metrics,
                           config, checkpoint, checkpoint_kind, created_at, updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "mdl_no_auth",
            "no auth model",
            "Ridge",
            "ds_test",
            "validated",
            "{}",
            "{}",
            "{}",
            "exact",
            "2024-05-01T10:00:00Z",
            "2024-05-01T10:00:00Z",
        ),
    )
    approval = client.post(
        "/api/models/mdl_no_auth/approvals",
        json={"kind": "paper"},
    )
    assert approval.status_code == 201, approval.text
    # No signing fields are required: the server records a neutral actor and
    # an automatic reason so the audit log is never empty.
    assert approval.json()["actor"] == "local-operator"
    assert approval.json()["reason"]

    gc = client.post("/api/cache/gc")
    assert gc.status_code == 200, gc.text
    assert gc.json()["removed"] == 0


def test_admin_token_header_is_ignored_not_required(client: TestClient) -> None:
    """A stray X-Admin-Token header must not break or gate a normal call."""
    response = client.post(
        "/api/cache/gc",
        headers={"X-Admin-Token": "whatever"},
    )
    assert response.status_code == 200, response.text
