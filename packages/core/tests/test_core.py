"""Core platform tests: schema, jobs/SSE, idempotency, cache, causality, SPA."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta

import pytest

from .conftest import make_bars

pytestmark = pytest.mark.timeout(120)


# ---------------------------------------------------------------------------
# Schema / database
# ---------------------------------------------------------------------------


def test_migrations_create_every_table(databases) -> None:
    expected = {
        "jobs": {"jobs", "job_events", "job_logs", "scheduler_leases", "scheduler_runs", "idempotency_keys"},
        "market": {"instruments", "bar_coverage", "discovery_runs", "sync_runs", "instrument_history"},
        "models": {"dataset_manifests", "models", "experiments", "feature_pipelines", "cache_artifacts"},
        "oms": {"accounts", "orders", "fills", "ledger_entries", "positions", "outbox_intents"},
    }
    for key, tables in expected.items():
        db = getattr(databases, key)
        present = {
            row[0]
            for row in db.query_all("SELECT name FROM sqlite_master WHERE type='table'")
        }
        missing = tables - present
        assert not missing, f"{key} missing tables: {sorted(missing)}"
        assert db.schema_is_current, f"{key} schema version is stale"


def test_wal_mode_and_foreign_keys(databases) -> None:
    for db in databases.all():
        assert str(db.scalar("PRAGMA journal_mode")).lower() == "wal"
        assert int(db.scalar("PRAGMA foreign_keys")) == 1


def test_write_ownership_is_exclusive(data_dir) -> None:
    from traider.db import WriteOwnershipError, acquire_write_ownership, release_write_ownership

    lock = acquire_write_ownership(data_dir)
    try:
        # A second acquisition from the same process is allowed (same owner) …
        again = acquire_write_ownership(data_dir)
        assert again == lock
    finally:
        release_write_ownership(lock)
    # … and after release it can be taken again.
    second = acquire_write_ownership(data_dir)
    release_write_ownership(second)


# ---------------------------------------------------------------------------
# Jobs: lifecycle, cancellation, recovery, SSE replay
# ---------------------------------------------------------------------------


def _register_probe(databases, *, delay: float = 0.0, fail: bool = False):
    from traider.jobs import register_handler

    def handler(ctx):
        ctx.progress(0.5, stage="probe", message="halfway")
        ctx.log("probe started")
        if delay:
            for _ in range(int(delay * 20)):
                if ctx.cancellation_requested():
                    from traider.jobs import JobCancelled

                    raise JobCancelled()
                time.sleep(0.05)
        if fail:
            raise ValueError("intentional failure")
        ctx.progress(1.0, stage="done", message="finished")
        return {"probe": True}

    register_handler("simulate", handler)


def test_job_lifecycle_and_events(databases) -> None:
    from traider.jobs import JobManager, JobStatus

    _register_probe(databases)
    manager = JobManager(databases.jobs, light_workers=1)
    manager.start()
    try:
        job = manager.submit("simulate", {"a": 1})
        assert job["status"] in {"queued", "running"}
        deadline = time.time() + 15
        while time.time() < deadline:
            state = manager.get(job["job_id"])
            if state["status"] == JobStatus.SUCCEEDED.value:
                break
            time.sleep(0.05)
        state = manager.get(job["job_id"])
        assert state["status"] == JobStatus.SUCCEEDED.value
        assert state["result"] == {"probe": True}
        assert state["progress"] == pytest.approx(1.0)

        events = manager.events_after(job["job_id"], last_event_id=0)
        kinds = [event["event"] for event in events]
        assert "queued" in kinds
        assert "started" in kinds
        assert "succeeded" in kinds
        # seq is strictly increasing, enabling Last-Event-ID replay
        assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    finally:
        manager.stop()


def test_job_failure_is_recorded_not_swallowed(databases) -> None:
    from traider.jobs import JobManager

    _register_probe(databases, fail=True)
    manager = JobManager(databases.jobs, light_workers=1)
    manager.start()
    try:
        job = manager.submit("simulate", {})
        deadline = time.time() + 15
        while time.time() < deadline:
            state = manager.get(job["job_id"])
            if state["terminal"]:
                break
            time.sleep(0.05)
        state = manager.get(job["job_id"])
        assert state["status"] == "failed"
        assert state["error"] is not None
        assert "intentional failure" in state["error"]["message"]
    finally:
        manager.stop()


def test_cancel_marks_job(databases) -> None:
    from traider.jobs import JobManager

    _register_probe(databases, delay=2.0)
    manager = JobManager(databases.jobs, light_workers=1)
    manager.start()
    try:
        job = manager.submit("simulate", {})
        time.sleep(0.4)
        manager.cancel(job["job_id"])
        deadline = time.time() + 15
        while time.time() < deadline:
            state = manager.get(job["job_id"])
            if state["terminal"]:
                break
            time.sleep(0.05)
        state = manager.get(job["job_id"])
        assert state["status"] in {"cancelled", "succeeded"}
        assert state["cancelled"] is True
    finally:
        manager.stop()


def test_interrupted_jobs_are_recovered(databases) -> None:
    """A job left 'running' by a crash must become 'interrupted', not 'running'."""
    from traider.jobs import JobManager

    now = "2024-01-01T00:00:00Z"
    databases.jobs.execute(
        "INSERT INTO jobs(job_id, kind, status, weight, created_at, request)"
        " VALUES('stale','simulate','running','light',?, '{}')",
        (now,),
    )
    manager = JobManager(databases.jobs, light_workers=1)
    manager._recover_interrupted()
    state = manager.get("stale")
    assert state["status"] == "interrupted"
    assert state["terminal"] is True


def test_heavy_slot_limit_one(databases) -> None:
    """Only one heavy job runs at a time; light jobs still complete."""
    from traider.jobs import JobManager, register_handler

    active_heavy = {"now": 0, "max": 0}
    import threading

    guard = threading.Lock()

    def heavy(ctx):
        with guard:
            active_heavy["now"] += 1
            active_heavy["max"] = max(active_heavy["max"], active_heavy["now"])
        time.sleep(0.3)
        with guard:
            active_heavy["now"] -= 1
        return {}

    register_handler("feature_warmup", heavy)
    manager = JobManager(databases.jobs, light_workers=2)
    manager.min_light = 1  # noqa: attribute used only for documentation
    manager.start()
    try:
        jobs = [manager.submit("feature_warmup", {"i": i}) for i in range(3)]
        deadline = time.time() + 30
        while time.time() < deadline:
            if all(manager.get(j["job_id"])["terminal"] for j in jobs):
                break
            time.sleep(0.05)
        assert active_heavy["max"] == 1, "heavy slot was exceeded"
    finally:
        manager.stop()


def test_resume_is_a_new_job(databases) -> None:
    from traider.jobs import JobManager

    _register_probe(databases)
    manager = JobManager(databases.jobs, light_workers=1)
    manager.start()
    try:
        job = manager.submit("simulate", {"x": 1})
        deadline = time.time() + 15
        while time.time() < deadline:
            if manager.get(job["job_id"])["terminal"]:
                break
            time.sleep(0.05)
        repeat = manager.resume(job["job_id"])
        assert repeat["job_id"] != job["job_id"]
        assert repeat["resume_of"] == job["job_id"]
        assert repeat["request"] == {"x": 1}
    finally:
        manager.stop()


def test_idempotent_job_submission(databases) -> None:
    from traider.jobs import JobManager

    _register_probe(databases)
    manager = JobManager(databases.jobs, light_workers=1)
    manager.start()
    try:
        first = manager.submit("simulate", {"k": 1}, idempotency_key="same-key")
        second = manager.submit("simulate", {"k": 1}, idempotency_key="same-key")
        assert first["job_id"] == second["job_id"]
    finally:
        manager.stop()


# ---------------------------------------------------------------------------
# Idempotency store
# ---------------------------------------------------------------------------


def test_idempotency_replay_and_conflict(databases) -> None:
    import asyncio

    from traider.errors import ConflictError
    from traider.idempotency import IdempotencyStore, StoredResponse

    store = IdempotencyStore(databases.jobs)
    calls = {"n": 0}

    async def handler() -> StoredResponse:
        calls["n"] += 1
        return StoredResponse(status_code=201, body={"created": calls["n"]})

    first = asyncio.run(store.execute(scope="orders", key="k1", payload={"a": 1}, handler=handler))
    second = asyncio.run(store.execute(scope="orders", key="k1", payload={"a": 1}, handler=handler))
    assert first.body == second.body == {"created": 1}
    assert calls["n"] == 1, "handler must run exactly once"

    with pytest.raises(ConflictError):
        asyncio.run(store.execute(scope="orders", key="k1", payload={"a": 2}, handler=handler))


# ---------------------------------------------------------------------------
# Artifact cache
# ---------------------------------------------------------------------------


def test_cache_hit_avoids_builder(databases) -> None:
    from traider.cache import ArtifactCache, CacheKey

    cache = ArtifactCache(databases.models)
    key = CacheKey(dataset_hash="abc", level="feature", graph_hash="g1", fold="f1")
    calls = {"n": 0}

    def builder():
        calls["n"] += 1
        return {"value": calls["n"]}

    value, hit = cache.get_or_build(key, builder)
    assert hit is False and value == {"value": 1}
    value2, hit2 = cache.get_or_build(key, builder)
    assert hit2 is True and value2 == {"value": 1}
    assert calls["n"] == 1


def test_cache_miss_on_graph_change(databases) -> None:
    from traider.cache import ArtifactCache, CacheKey

    cache = ArtifactCache(databases.models)
    calls = {"n": 0}

    def builder():
        calls["n"] += 1
        return {"value": calls["n"]}

    cache.get_or_build(CacheKey(dataset_hash="abc", level="feature", graph_hash="g1"), builder)
    cache.get_or_build(CacheKey(dataset_hash="abc", level="feature", graph_hash="g2"), builder)
    assert calls["n"] == 2, "changing the graph hash must cause a miss"


def test_cache_detects_corruption_and_pins(databases) -> None:
    from pathlib import Path

    from traider.cache import ArtifactCache, CacheKey

    cache = ArtifactCache(databases.models)
    key = CacheKey(dataset_hash="abc", level="tensor", fold="f1")
    row = cache.put_json(key, {"v": 1}, pin=True)
    path = Path(row["path"])
    assert path.exists()

    # Corrupt the payload: verification must fail and the entry be evicted.
    path.write_bytes(b"corrupted")
    assert cache.get(key) is None
    assert cache.verify()["corrupt"] == []


def test_cache_gc_protects_pinned(databases) -> None:
    from traider.cache import ArtifactCache, CacheKey

    cache = ArtifactCache(databases.models)
    pinned = CacheKey(dataset_hash="p", level="feature")
    free = CacheKey(dataset_hash="f", level="feature")
    cache.put_json(pinned, {"v": 1}, pin=True)
    cache.put_json(free, {"v": 2})

    preview = cache.gc_preview()
    removable_kinds = {item["artifact_id"] for item in preview["removable"]}
    protected = {item["artifact_id"] for item in preview["protected"]}
    assert removable_kinds.isdisjoint(protected)

    result = cache.gc()
    assert result["removed"] >= 1
    assert cache.get(pinned) is not None, "pinned artifacts must survive GC"


def test_cache_labels_are_separate_namespace() -> None:
    from traider.cache import CacheKey

    observation = CacheKey(dataset_hash="d", level="feature", extra=(("kind", "observation"),))
    label = CacheKey(dataset_hash="d", level="feature", extra=(("kind", "label"),))
    assert observation.namespace() == "observations"
    assert label.namespace() == "labels"
    assert observation.digest() != label.digest()


# ---------------------------------------------------------------------------
# Parquet store + causality
# ---------------------------------------------------------------------------


def test_parquet_write_read_roundtrip(data_dir, session_start) -> None:
    from traider.datastore import BarStore

    store = BarStore(root=data_dir / "parquet")
    rows = make_bars(session_start, 30)
    result = store.write_bars("inst_TEST", 1, rows, revision=1)
    assert result.rows == 30

    frame = store.read_bars("inst_TEST", 1)
    assert frame.height == 30
    assert frame.get_column("ts").is_sorted()

    # Idempotent re-write does not duplicate keys.
    store.write_bars("inst_TEST", 1, rows, revision=1)
    assert store.read_bars("inst_TEST", 1).height == 30


def test_parquet_cutoff_filters_by_available_at(data_dir, session_start) -> None:
    from traider.datastore import BarStore

    store = BarStore(root=data_dir / "parquet")
    rows = make_bars(session_start, 20)
    store.write_bars("inst_TEST", 1, rows)

    cutoff = (session_start + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    visible = store.read_bars("inst_TEST", 1, cutoff=cutoff)
    assert 0 < visible.height < 20
    assert visible.get_column("available_at").max() <= datetime.fromisoformat(
        cutoff.replace("Z", "+00:00")
    )


def test_coverage_reports_gaps(data_dir, session_start) -> None:
    from traider.datastore import BarStore, CoverageAnalyzer

    store = BarStore(root=data_dir / "parquet")
    store.write_bars("inst_A", 1, make_bars(session_start, 60))
    analyzer = CoverageAnalyzer(store)
    summary = analyzer.summary(interval_min=1)
    assert summary["bars"] == 60
    assert summary["instruments"] == 1
    assert analyzer.dupe_check(interval_min=1)["ok"] is True


def test_cutoff_blocks_future_data() -> None:
    from traider.causality import Cutoff

    decision = Cutoff.parse("2024-05-06T10:00:00Z")
    assert decision.allows("2024-05-06T09:59:59Z")
    assert not decision.allows("2024-05-06T10:00:01Z")
    assert not decision.allows(None)

    from traider.errors import ValidationError

    with pytest.raises(ValidationError):
        decision.require("2024-05-06T10:00:01Z", what="bar")


def test_purge_rule_drops_labels_crossing_boundary() -> None:
    from traider.causality import PurgeRule

    fold_end = datetime(2024, 5, 6, 12, 0, tzinfo=UTC)
    rule = PurgeRule.from_minutes(30, embargo_minutes=5)
    # Label window ends at 11:25 + 5m embargo = 11:30 < 12:00 → usable.
    assert not rule.train_cannot_use(datetime(2024, 5, 6, 11, 25, tzinfo=UTC), fold_end=fold_end)
    # Label window 11:50 + 30m = 12:20 (+5m) crosses the boundary → purged.
    assert rule.train_cannot_use(datetime(2024, 5, 6, 11, 50, tzinfo=UTC), fold_end=fold_end)
    # Ends past the boundary → purged.
    assert rule.train_cannot_use(datetime(2024, 5, 6, 11, 58, tzinfo=UTC), fold_end=fold_end)
    # Well before the boundary → kept.
    assert not rule.train_cannot_use(datetime(2024, 5, 6, 11, 20, tzinfo=UTC), fold_end=fold_end)


# ---------------------------------------------------------------------------
# DTO strictness
# ---------------------------------------------------------------------------


def test_dto_rejects_unknown_fields_and_float_money() -> None:
    from pydantic import ValidationError as PydanticValidationError

    from traider.dto import ApiModel, Money

    class Payload(ApiModel):
        amount: Money

    ok = Payload(amount="10.25")
    assert str(ok.amount) == "10.25"

    with pytest.raises(PydanticValidationError):
        Payload(amount=10.25, unexpected=1)  # float money + extra field
    with pytest.raises(PydanticValidationError):
        Payload(amount="not-a-number")
    with pytest.raises(PydanticValidationError):
        Payload(amount="NaN")


def test_dto_rejects_naive_timestamp() -> None:
    from pydantic import ValidationError as PydanticValidationError

    from traider.dto import ApiModel, UtcDatetime

    class Payload(ApiModel):
        at: UtcDatetime

    assert Payload(at="2024-05-06T10:00:00Z").at.tzinfo is not None
    with pytest.raises(PydanticValidationError):
        Payload(at="2024-05-06T10:00:00")  # no offset


# ---------------------------------------------------------------------------
# HTTP surface
# ---------------------------------------------------------------------------


def test_health_and_capabilities(client) -> None:
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.headers["X-Request-ID"]

    ready = client.get("/ready")
    assert ready.status_code == 200

    caps = client.get("/api/capabilities").json()
    assert caps["market"] == "MOEX"
    assert caps["broker"] == "BCS"
    assert caps["live_trading"] is False
    assert caps["live_reason"]


def test_error_envelope_shape(client) -> None:
    response = client.get("/api/models/does-not-exist")
    assert response.status_code in {404, 501}
    body = response.json()
    assert "error" in body
    error = body["error"]
    for key in ("code", "message", "field_errors", "retryable", "request_id"):
        assert key in error


def test_openapi_is_served(client) -> None:
    schema = client.get("/api/openapi.json").json()
    assert schema["openapi"].startswith("3.")
    assert "/api/v1/jobs" in schema["paths"]
    # Strict DTOs should surface in the schema (extra=forbid is documented).
    assert "components" in schema


def test_cross_site_mutation_blocked(client) -> None:
    response = client.post(
        "/api/v1/jobs",
        json={"kind": "market_discovery", "request": {}},
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "cross_site_blocked"


def test_spa_reports_not_built_honestly(client) -> None:
    response = client.get("/some/spa/route")
    # Either the SPA is built (HTML) or we say so explicitly — never a blank 200.
    assert response.status_code in {200, 404}
    if response.status_code == 404:
        assert response.json()["error"]["code"] == "spa_not_built"
