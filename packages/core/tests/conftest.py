"""Shared pytest fixtures.

Each test gets an isolated data directory so the SQLite files, Parquet store and
artifact cache never bleed between tests. The settings/database/cache singletons
are reset before and after every test.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
CORE_ROOT = REPO_ROOT / "packages" / "core"
if str(CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(CORE_ROOT))


def _reset_singletons() -> None:
    from traider.cache import reset_artifact_cache
    from traider.config import reset_settings_cache
    from traider.db import reset_databases
    from traider.jobs import reset_job_manager
    from traider.scheduler import reset_scheduler

    for reset in (
        reset_job_manager,
        reset_scheduler,
        reset_artifact_cache,
        reset_databases,
        reset_settings_cache,
    ):
        try:
            reset()
        except Exception:  # noqa: BLE001 - teardown must never mask a test failure
            pass


@pytest.fixture()
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Isolated writable data directory with all singletons reset."""
    _reset_singletons()
    root = tmp_path / "var"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TRAIDER_DATA_DIR", str(root))
    monkeypatch.setenv("CACHE_DIR", str(root / "cache"))
    monkeypatch.setenv("OMS_DB", str(root / "oms.sqlite3"))
    monkeypatch.setenv("JOBS_DB", str(root / "jobs.sqlite3"))
    monkeypatch.setenv("MODELS_DB", str(root / "models.sqlite3"))
    monkeypatch.setenv("MARKET_DB", str(root / "market.sqlite3"))
    monkeypatch.setenv("MOEX_MAX_RETRIES", "0")
    _reset_singletons()
    yield root
    _reset_singletons()


@pytest.fixture()
def databases(data_dir: Path):
    from traider.db import get_databases

    return get_databases()


@pytest.fixture()
def client(data_dir: Path):
    """FastAPI TestClient without the background runtime (no scheduler thread)."""
    from fastapi.testclient import TestClient

    from traider.api import create_app
    from traider.scheduler import get_scheduler

    app = create_app(start_runtime=False)
    # Register default schedules but never start the lease loop in tests.
    scheduler = get_scheduler()
    scheduler._has_lease = False
    with TestClient(app) as test_client:
        yield test_client


def make_bars(
    start: datetime,
    count: int,
    *,
    interval_min: int = 1,
    base_price: float = 100.0,
    volume: float = 1000.0,
) -> list[dict[str, object]]:
    """Synthetic deterministic bars for causality/cache tests."""
    rows: list[dict[str, object]] = []
    price = base_price
    for index in range(count):
        moment = start + timedelta(minutes=index * interval_min)
        close = price + (index % 5) * 0.1
        rows.append(
            {
                "ts": moment,
                "available_at": moment + timedelta(minutes=interval_min),
                "open": price,
                "high": max(price, close) + 0.05,
                "low": min(price, close) - 0.05,
                "close": close,
                "volume": volume,
                "value": volume * close,
                "interval_min": interval_min,
            }
        )
        price = close
    return rows


@pytest.fixture()
def session_start() -> datetime:
    return datetime(2024, 5, 6, 7, 0, tzinfo=UTC)  # 10:00 Europe/Moscow
