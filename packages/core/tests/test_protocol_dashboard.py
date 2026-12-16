"""The dashboard must read the dataset that actually holds bars, and read it cheaply.

Two defects met here:

* ``/api/v1/research/protocol`` and ``/verdicts`` measured a dataset by loading
  every Parquet partition into Polars just to display two dates. On a 720 000-bar
  dataset that took over five seconds per poll, so the overview was stuck on
  «Загрузка данных».
* ``_latest_manifest_id`` ordered by ``created_at`` alone. A manifest row is
  created *before* its download runs, and a cancelled or failed download leaves an
  empty one behind, so the dashboard could report «Недостаточно данных» over a
  full store.

The tests pin both: the cheap path returns the manifest's own measured numbers
without touching the store, and "latest" means the latest one with bars.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient

from traider.db import get_databases


def _manifest(
    manifest_id: str,
    *,
    bars: int,
    created_at: str,
    start_at: str = "2024-05-01T00:00:00Z",
    end_at: str = "2026-11-30T23:59:59Z",
    instruments: int = 20,
) -> None:
    get_databases().models.execute(
        "INSERT OR REPLACE INTO dataset_manifests(manifest_id, name, symbol, source,"
        " interval_min, start_at, end_at, instruments, bar_count, content_hash, quality,"
        " coverage, availability, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            manifest_id,
            manifest_id,
            "",
            "moex-iss",
            15,
            start_at,
            end_at,
            json.dumps([f"inst_{index}" for index in range(instruments)]),
            bars,
            "",
            "{}",
            "{}",
            "verified",
            created_at,
            created_at,
        ),
    )


def _coverage(first_day: str, last_day: str, *, interval_min: int = 15, instruments: int = 20) -> None:
    """A few measured sessions, as the real sync writes them.

    ``bar_coverage`` is what tells the protocol how many sessions were actually
    traded; a manifest row alone carries dates and a bar count.
    """
    market = get_databases().market
    for index in range(instruments):
        market.execute(
            "INSERT OR REPLACE INTO bar_coverage(instrument_id, interval_min, day,"
            " bar_count, first_ts, last_ts, revision, status, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (
                f"inst_{index}",
                interval_min,
                first_day,
                26,
                f"{first_day}T07:00:00Z",
                f"{last_day}T20:30:00Z",
                1,
                "complete",
                "2026-01-01T00:00:00Z",
            ),
        )


def test_latest_manifest_is_the_newest_one_with_bars(client: TestClient) -> None:
    """An empty manifest must not shadow a full one."""
    from traider.routers.research import _latest_manifest_id

    _manifest("ds_full", bars=721_986, created_at="2026-01-01T00:00:00Z")
    _manifest("ds_empty", bars=0, created_at="2026-06-01T00:00:00Z")
    assert _latest_manifest_id() == "ds_full"


def test_protocol_reads_the_manifest_without_loading_the_store(client: TestClient) -> None:
    """The cheap path reports measured numbers and never touches Parquet."""
    _manifest("ds_protocol", bars=721_986, created_at="2026-01-01T00:00:00Z")
    _coverage("2024-05-02", "2026-11-30")
    response = client.get("/api/v1/research/protocol", params={"dataset": "ds_protocol"})
    assert response.status_code == 200
    body = response.json()
    assert body["history"]["bars"] == 721_986
    assert body["history"]["instruments"] == 20
    assert body["history"]["sufficient"] is True, (
        "30 months of stored bars must be recognised as enough history"
    )


def test_verdicts_use_the_measured_manifest(client: TestClient) -> None:
    _manifest("ds_verdicts", bars=500_000, created_at="2026-01-01T00:00:00Z")
    _coverage("2024-05-02", "2026-11-30")
    body = client.get("/api/v1/research/verdicts", params={"dataset": "ds_verdicts"}).json()
    assert body["history_sufficient"] is True
    # No experiment exists yet, so the goal is undecided — but for the right
    # reason: the data is sufficient, the measurement is missing.
    assert body["goal"]["verdict"] == "insufficient"
    assert "измеренного результата" in body["goal"]["reason"]
    assert body["net_pnl_pct"] is None


def test_manifest_summary_does_not_read_partitions(monkeypatch: Any) -> None:
    """A missing Parquet store must not break the summary (it reads the row only)."""
    from traider.research import trainer as T

    _manifest("ds_summary", bars=1000, created_at="2026-01-01T00:00:00Z")

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("manifest_summary must not load the store")

    monkeypatch.setattr(T, "load_dataset_frame", _boom)
    summary = T.manifest_summary("ds_summary")
    assert summary["bar_count"] == 1000
    assert summary["source"] == "manifest"
    assert summary["first_ts"].startswith("2024-05-01")
