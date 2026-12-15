"""Content-addressed artifact cache.

Levels (per spec §8): ``raw``, ``bars``, ``feature``, ``split``, ``scaler``,
``tensor``. The key is a hash over every input that makes a computation
reproducible::

    dataset content hash · revision policy · cutoff/calendar · universe policy
    · graph hash · implementation/dependency version · fold · dtype · horizon

Guarantees:

* read-through before any builder runs;
* one lock per key so two jobs cannot build the same artifact twice;
* checksum verified on read, corrupt entries are evicted and rebuilt;
* atomic publish (temp file + ``os.replace``);
* pins keep artifacts referenced by active models, and GC refuses to remove
  pinned or leased entries;
* scaler entries additionally record ``train_indices`` and the fit policy so a
  later audit can prove the scaler never saw validation data.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import get_settings
from .db import Database, get_databases
from .timeutil import from_iso, to_iso, utc_now

LEVELS = ("raw", "bars", "feature", "split", "scaler", "tensor")


@dataclass(frozen=True, slots=True)
class CacheKey:
    """All inputs that determine an artifact's identity."""

    dataset_hash: str
    level: str
    graph_hash: str = ""
    revision_policy: str = "latest"
    cutoff: str = ""
    calendar: str = "MOEX"
    universe_policy: str = ""
    impl_version: str = "1"
    fold: str = ""
    dtype: str = ""
    horizon: int = 0
    extra: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.level not in LEVELS:
            raise ValueError(f"unknown cache level {self.level!r}")

    def digest(self) -> str:
        material = json.dumps(
            {
                "dataset": self.dataset_hash,
                "level": self.level,
                "graph": self.graph_hash,
                "revision_policy": self.revision_policy,
                "cutoff": self.cutoff,
                "calendar": self.calendar,
                "universe_policy": self.universe_policy,
                "impl_version": self.impl_version,
                "fold": self.fold,
                "dtype": self.dtype,
                "horizon": self.horizon,
                "extra": list(self.extra),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def namespace(self) -> str:
        """Labels live in their own namespace and never leak into observations."""
        return "labels" if self.extra and dict(self.extra).get("kind") == "label" else "observations"


@dataclass(slots=True)
class CacheStats:
    hits: int = 0
    misses: int = 0
    bytes_served: int = 0
    build_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        total = self.hits + self.misses
        return {
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": round(self.hits / total, 4) if total else 0.0,
            "bytes_served": self.bytes_served,
            "build_seconds": round(self.build_seconds, 4),
        }


class ArtifactCache:
    def __init__(self, db: Database | None = None, root: Path | None = None) -> None:
        self.db = db or get_databases().models
        self.root = root or (get_settings().cache_dir / "artifacts")
        self.root.mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self.stats = CacheStats()

    # -- locking -----------------------------------------------------------
    def _lock_for(self, key: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    def lock(self, key: CacheKey) -> threading.Lock:
        return self._lock_for(key.digest())

    # -- lookup ------------------------------------------------------------
    def get(self, key: CacheKey) -> dict[str, Any] | None:
        """Return metadata for a valid cached artifact, or ``None``."""
        row = self.db.query_one(
            "SELECT * FROM cache_artifacts WHERE kind=? AND cache_key=?",
            (key.level, key.digest()),
        )
        if row is None:
            self.stats.misses += 1
            return None
        path = Path(row["path"])
        if not path.exists():
            self._evict(row["artifact_id"])
            self.stats.misses += 1
            return None
        if not verify_file(path, row["checksum"]):
            self._evict(row["artifact_id"])
            self.stats.misses += 1
            return None
        self.stats.hits += 1
        self.stats.bytes_served += int(row["size_bytes"] or 0)
        self.db.execute(
            "UPDATE cache_artifacts SET hits=hits+1, last_hit_at=? WHERE artifact_id=?",
            (to_iso(utc_now()), row["artifact_id"]),
        )
        return dict(row)

    def read_bytes(self, key: CacheKey) -> bytes | None:
        row = self.get(key)
        if row is None:
            return None
        return Path(row["path"]).read_bytes()

    def read_json(self, key: CacheKey) -> Any | None:
        raw = self.read_bytes(key)
        return None if raw is None else json.loads(raw.decode("utf-8"))

    # -- publish -----------------------------------------------------------
    def put_bytes(
        self,
        key: CacheKey,
        payload: bytes,
        *,
        dependencies: list[str] | None = None,
        dtype: str | None = None,
        shape: list[int] | None = None,
        pin: bool = False,
        suffix: str = ".bin",
    ) -> dict[str, Any]:
        from .ids import artifact_id as new_artifact_id

        digest = key.digest()
        checksum = hashlib.sha256(payload).hexdigest()
        artifact_dir = self.root / key.level / digest[:2]
        artifact_dir.mkdir(parents=True, exist_ok=True)
        target = artifact_dir / f"{digest}{suffix}"
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(payload)
        os.replace(tmp, target)

        artifact = new_artifact_id()
        now = to_iso(utc_now())
        with self.db.transaction() as tx:
            tx.execute(
                """
                INSERT INTO cache_artifacts(artifact_id, kind, cache_key, path, size_bytes, checksum,
                                            dtype, shape, dependencies, pins, created_at, verified_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(kind, cache_key) DO UPDATE SET
                    path=excluded.path, size_bytes=excluded.size_bytes, checksum=excluded.checksum,
                    dtype=excluded.dtype, shape=excluded.shape, dependencies=excluded.dependencies,
                    verified_at=excluded.verified_at
                """,
                (
                    artifact,
                    key.level,
                    digest,
                    str(target),
                    len(payload),
                    checksum,
                    dtype,
                    json.dumps(shape) if shape else None,
                    json.dumps(dependencies or []),
                    1 if pin else 0,
                    now,
                    now,
                ),
            )
        row = self.db.query_one(
            "SELECT * FROM cache_artifacts WHERE kind=? AND cache_key=?", (key.level, digest)
        )
        return dict(row) if row else {"artifact_id": artifact, "cache_key": digest}

    def put_json(self, key: CacheKey, value: Any, **kwargs: Any) -> dict[str, Any]:
        payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        kwargs.pop("suffix", None)
        return self.put_bytes(key, payload, suffix=".json", **kwargs)

    def put_numpy(self, key: CacheKey, array: Any, **kwargs: Any) -> dict[str, Any]:
        """Persist a NumPy array as a ``.npy`` memmap-ready file."""
        import io

        buffer = io.BytesIO()
        import numpy as np

        np.save(buffer, array, allow_pickle=False)
        payload = buffer.getvalue()
        return self.put_bytes(
            key, payload, suffix=".npy", dtype=str(array.dtype), shape=list(array.shape), **kwargs
        )

    def read_numpy(self, key: CacheKey) -> Any | None:
        raw = self.read_bytes(key)
        if raw is None:
            return None
        import io

        import numpy as np

        return np.load(io.BytesIO(raw), allow_pickle=False)

    # -- read-through ------------------------------------------------------
    def get_or_build(
        self,
        key: CacheKey,
        builder: Any,
        *,
        dependencies: list[str] | None = None,
        suffix: str = ".json",
    ) -> tuple[Any, bool]:
        """Return ``(value, hit)``; ``builder`` is called at most once per key."""
        row = self.get(key)
        if row is not None:
            raw = Path(row["path"]).read_text(encoding="utf-8")
            return json.loads(raw), True
        with self.lock(key):
            row = self.get(key)  # double-checked: another thread may have built it
            if row is not None:
                return json.loads(Path(row["path"]).read_text(encoding="utf-8")), True
            started = time.perf_counter()
            value = builder()
            self.stats.build_seconds += time.perf_counter() - started
            self.put_json(key, value, dependencies=dependencies, suffix=suffix)
            return value, False

    # -- management --------------------------------------------------------
    def pin(self, key: CacheKey, *, pinned: bool = True) -> None:
        self.db.execute(
            "UPDATE cache_artifacts SET pins=? WHERE kind=? AND cache_key=?",
            (1 if pinned else 0, key.level, key.digest()),
        )

    def lease(self, key: CacheKey, *, seconds: int = 900) -> None:
        until = utc_now().timestamp() + seconds
        self.db.execute(
            "UPDATE cache_artifacts SET lease_until=? WHERE kind=? AND cache_key=?",
            (to_iso(_from_epoch(until)), key.level, key.digest()),
        )

    def verify(self) -> dict[str, Any]:
        rows = self.db.query_all("SELECT * FROM cache_artifacts")
        corrupt: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        checked = 0
        for row in rows:
            checked += 1
            path = Path(row["path"])
            if not path.exists():
                missing.append({"artifact_id": row["artifact_id"], "kind": row["kind"]})
                continue
            if not verify_file(path, row["checksum"]):
                corrupt.append({"artifact_id": row["artifact_id"], "kind": row["kind"]})
                continue
            self.db.execute(
                "UPDATE cache_artifacts SET verified_at=? WHERE artifact_id=?",
                (to_iso(utc_now()), row["artifact_id"]),
            )
        return {
            "checked": checked,
            "corrupt": corrupt,
            "missing": missing,
            "ok": not corrupt and not missing,
        }

    def gc_preview(self, *, keep_last: int = 0) -> dict[str, Any]:
        rows = self.db.query_all(
            "SELECT * FROM cache_artifacts ORDER BY created_at DESC"
        )
        removable: list[dict[str, Any]] = []
        protected: list[dict[str, Any]] = []
        now = utc_now()
        for index, row in enumerate(rows):
            reasons: list[str] = []
            if int(row["pins"] or 0) > 0:
                reasons.append("pinned")
            lease_until = row["lease_until"]
            if lease_until:
                with contextlib.suppress(ValueError):
                    if from_iso(lease_until) > now:
                        reasons.append("leased")
            if index < keep_last:
                reasons.append("recent")
            entry = {
                "artifact_id": row["artifact_id"],
                "kind": row["kind"],
                "size_bytes": int(row["size_bytes"] or 0),
                "created_at": row["created_at"],
            }
            if reasons:
                protected.append({**entry, "reasons": reasons})
            else:
                removable.append(entry)
        total = sum(item["size_bytes"] for item in removable)
        return {
            "removable": removable,
            "protected": protected,
            "reclaimable_bytes": total,
            "count": len(removable),
        }

    def gc(self, *, artifact_ids: list[str] | None = None) -> dict[str, Any]:
        """Delete removable cache artifacts.

        Pinned and leased artifacts are never eligible: GC works only on the
        ``removable`` set produced by :meth:`gc_preview`, so a running job's
        inputs cannot be deleted underneath it. This is a local single-user
        product with no authentication, so no admin token gates the call.
        """
        preview = self.gc_preview()
        allowed = {item["artifact_id"] for item in preview["removable"]}
        targets = [aid for aid in (artifact_ids or allowed) if aid in allowed]
        removed = 0
        for artifact in targets:
            row = self.db.query_one("SELECT * FROM cache_artifacts WHERE artifact_id=?", (artifact,))
            if row is None:
                continue
            with contextlib.suppress(OSError):
                Path(row["path"]).unlink()
            self.db.execute("DELETE FROM cache_artifacts WHERE artifact_id=?", (artifact,))
            removed += 1
        return {
            "removed": removed,
            "requested": len(artifact_ids or []),
            "protected": len(preview["protected"]),
        }

    def _evict(self, artifact: str) -> None:
        row = self.db.query_one("SELECT path FROM cache_artifacts WHERE artifact_id=?", (artifact,))
        if row:
            with contextlib.suppress(OSError):
                Path(row["path"]).unlink()
            self.db.execute("DELETE FROM cache_artifacts WHERE artifact_id=?", (artifact,))

    def stats_dict(self, *, limit: int = 500) -> dict[str, Any]:
        rows = self.db.query_all(
            "SELECT kind, COUNT(*) AS n, COALESCE(SUM(size_bytes),0) AS bytes,"
            " COALESCE(SUM(hits),0) AS hits, COALESCE(SUM(pins),0) AS pins"
            " FROM cache_artifacts GROUP BY kind"
        )
        by_level = {
            row["kind"]: {
                "count": int(row["n"]),
                "bytes": int(row["bytes"]),
                "hits": int(row["hits"]),
                "pins": int(row["pins"]),
            }
            for row in rows
        }
        total_bytes = sum(value["bytes"] for value in by_level.values())
        recent = self.db.query_all(
            "SELECT artifact_id, kind, size_bytes, hits, pins, created_at FROM cache_artifacts"
            " ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        return {
            "session": self.stats.to_dict(),
            "by_level": by_level,
            "total_bytes": total_bytes,
            "artifacts": [dict(row) for row in recent],
        }

    def purge_all(self) -> None:
        """Test hook: drop every artifact on disk and in the index."""
        self.db.execute("DELETE FROM cache_artifacts")
        if self.root.exists():
            shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir(parents=True, exist_ok=True)


def verify_file(path: Path, expected: str | None, *, chunk: int = 1 << 20) -> bool:
    if expected is None:
        return path.exists()
    if not path.exists():
        return False
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest() == expected


def _from_epoch(seconds: float):  # -> datetime
    from datetime import UTC, datetime

    return datetime.fromtimestamp(seconds, tz=UTC)


def iter_cache_dirs(root: Path) -> Iterator[Path]:
    if not root.exists():
        return
    for level in LEVELS:
        base = root / level
        if base.exists():
            yield base


_cache: ArtifactCache | None = None
_cache_lock = threading.Lock()


def get_artifact_cache() -> ArtifactCache:
    global _cache
    if _cache is None:
        with _cache_lock:
            if _cache is None:
                _cache = ArtifactCache()
    return _cache


def reset_artifact_cache() -> None:
    global _cache
    with _cache_lock:
        _cache = None
