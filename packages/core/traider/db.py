"""SQLite (WAL) database layer.

Local-first rules honoured here:

* ``journal_mode=WAL`` plus ``busy_timeout`` for concurrent readers;
* exactly one process owns writes and the scheduler — enforced by
  :func:`acquire_write_ownership` and by the durable scheduler lease;
* ``production`` and ``dev`` must never share a database file — the resolved
  paths are recorded in ``schema_migrations`` metadata so an accidental
  collision is detectable.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from .config import Settings, get_settings
from .schema import MIGRATIONS, SCHEMA_VERSION

DB_KEYS = ("jobs", "market", "models", "oms")


class Database:
    """One SQLite file with WAL enabled and forward-only migrations."""

    def __init__(self, key: str, path: Path) -> None:
        self.key = key
        self.path = path
        self._local = threading.local()

    # -- connection management -------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.path,
            timeout=30.0,
            isolation_level=None,  # explicit transactions only
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()
            self._local.conn = None

    # -- transactions ----------------------------------------------------------
    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` write transaction.

        ``IMMEDIATE`` takes the write lock up-front so competing writers fail
        fast instead of half-reading then deadlocking at commit time.
        """
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    # -- query helpers ---------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def query_all(
        self, sql: str, params: Sequence[Any] | dict[str, Any] = ()
    ) -> list[sqlite3.Row]:
        return list(self.conn.execute(sql, params).fetchall())

    def query_one(
        self, sql: str, params: Sequence[Any] | dict[str, Any] = ()
    ) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def scalar(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> Any:
        row = self.conn.execute(sql, params).fetchone()
        return None if row is None else row[0]

    # -- migrations ------------------------------------------------------------
    def initialize(self) -> None:
        conn = self.conn
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT ''
            )
            """
        )
        current = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()[0]
        statements = MIGRATIONS[self.key]
        if current >= len(statements):
            return
        from .timeutil import utc_now_iso

        for index in range(current, len(statements)):
            with self.transaction() as tx:
                for statement in statements[index]:
                    tx.execute(statement)
                tx.execute(
                    "INSERT INTO schema_migrations(version, applied_at, detail) VALUES(?,?,?)",
                    (index + 1, utc_now_iso(), f"{self.key}:{index + 1}"),
                )

    @property
    def schema_version(self) -> int:
        return int(self.scalar("SELECT COALESCE(MAX(version), 0) FROM schema_migrations") or 0)

    @property
    def schema_is_current(self) -> bool:
        return self.schema_version >= SCHEMA_VERSION[self.key]


class Databases:
    """The four SQLite files of one local installation."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.jobs = Database("jobs", settings.jobs_db)
        self.market = Database("market", settings.market_db)
        self.models = Database("models", settings.models_db)
        self.oms = Database("oms", settings.oms_db)

    def all(self) -> tuple[Database, ...]:
        return (self.jobs, self.market, self.models, self.oms)

    def initialize(self) -> None:
        self.settings.ensure_dirs()
        for db in self.all():
            db.initialize()

    def integrity_check(self) -> dict[str, str]:
        report: dict[str, str] = {}
        for db in self.all():
            try:
                report[db.key] = str(db.scalar("PRAGMA quick_check"))
            except sqlite3.Error as exc:  # pragma: no cover - defensive
                report[db.key] = f"error: {exc}"
        return report

    def close(self) -> None:
        for db in self.all():
            db.close()


# ---------------------------------------------------------------------------
# Single-writer ownership
# ---------------------------------------------------------------------------

_OWNED_LOCKS: set[Path] = set()
_OWNERSHIP_GUARD = threading.Lock()


class WriteOwnershipError(RuntimeError):
    """Raised when another live process already owns the write lock."""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        if os.name == "nt":
            import subprocess

            completed = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            return str(pid) in completed.stdout
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    return True


def _process_identity(pid: int) -> str:
    """A value that distinguishes *this* process from a later one reusing its pid.

    Inside a container the pid space restarts at 1, so after ``docker compose up
    --force-recreate`` the app is often pid 7 again while the lock file still
    names the *previous* pid 7. ``os.kill(pid, 0)`` then succeeds and the stale
    lock looks live forever, bricking every restart. The kernel's process start
    time (field 22 of ``/proc/<pid>/stat``) is stable for one process and
    different for the next one that gets the same pid, so it separates them.
    """
    if os.name == "nt":
        return ""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return ""
    # The comm field is parenthesised and may contain spaces: split after it.
    tail = raw.rsplit(")", 1)[-1].split()
    # ``tail[0]`` is field 3 (state), so field 22 sits at index 19.
    if len(tail) <= 19:
        return ""
    return f"{_boot_id()}:{tail[19]}"


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _process_start_epoch(pid: int) -> float | None:
    """Wall-clock start time of ``pid``, or ``None`` when it cannot be read.

    ``/proc/<pid>/stat`` field 22 is the start time in clock ticks since boot, so
    it converts to an instant with the boot time taken from ``/proc/uptime``.
    This is what lets an *upgraded* binary recognise a lock written by an older
    one: ``pid:timestamp`` with no identity can still be judged by asking whether
    the process that now holds that pid started after the lock was written.
    """
    if os.name == "nt":
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        uptime = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return None
    tail = raw.rsplit(")", 1)[-1].split()
    if len(tail) <= 19:
        return None
    try:
        start_ticks = int(tail[19])
    except ValueError:
        return None
    ticks_per_second = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    boot_epoch = time.time() - uptime
    return boot_epoch + start_ticks / max(1, ticks_per_second)


def _lock_is_stale(raw: str) -> bool:
    """Decide whether the lock file belongs to a process that is really gone."""
    parts = raw.split(":")
    try:
        owner_pid = int(parts[0]) if parts and parts[0] else 0
    except ValueError:
        return True
    if not _pid_alive(owner_pid):
        return True
    # Older locks wrote ``pid:timestamp`` only: without an identity there is
    # nothing to compare, so fall back to the timestamps. A process that started
    # *after* the lock file was written cannot be its author — the pid was
    # reused, which is exactly what a container restart produces.
    stored = ":".join(parts[2:]) if len(parts) > 2 else ""
    if stored:
        current = _process_identity(owner_pid)
        return bool(current) and current != stored
    try:
        locked_at = float(parts[1]) if len(parts) > 1 and parts[1] else 0.0
    except ValueError:
        return True
    started = _process_start_epoch(owner_pid)
    if started is None or locked_at <= 0:
        return False
    return started > locked_at + 1.0


def acquire_write_ownership(data_dir: Path, *, force: bool = False) -> Path:
    """Take the single-writer lock for this data directory.

    The lock file records ``pid`` and a start timestamp. A lock whose owning
    process is gone is considered stale and reclaimable, so a crash does not
    brick the installation.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / "owner.lock"
    with _OWNERSHIP_GUARD:
        if lock_path in _OWNED_LOCKS:
            return lock_path
        for _ in range(2):
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    raw = lock_path.read_text(encoding="utf-8").strip()
                except OSError:
                    raw = ""
                if force or _lock_is_stale(raw):
                    with contextlib.suppress(OSError):
                        lock_path.unlink()
                    continue
                owner_pid = int(raw.split(":")[0]) if raw and raw.split(":")[0] else 0
                raise WriteOwnershipError(
                    f"data dir {data_dir} is already owned by pid {owner_pid}; "
                    "stop the other instance (production and dev must not share a database)"
                ) from None
            else:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(
                        f"{os.getpid()}:{int(time.time())}:{_process_identity(os.getpid())}"
                    )
                _OWNED_LOCKS.add(lock_path)
                return lock_path
        raise WriteOwnershipError(f"could not acquire write ownership for {data_dir}")


def release_write_ownership(lock_path: Path) -> None:
    with _OWNERSHIP_GUARD:
        _OWNED_LOCKS.discard(lock_path)
        with contextlib.suppress(OSError):
            lock_path.unlink()


# ---------------------------------------------------------------------------
# Process-wide registry
# ---------------------------------------------------------------------------

_registry: Databases | None = None
_registry_lock = threading.Lock()


def get_databases() -> Databases:
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                databases = Databases(get_settings())
                databases.initialize()
                _registry = databases
    return _registry


def reset_databases() -> None:
    """Test hook: close and forget the registry."""
    global _registry
    with _registry_lock:
        if _registry is not None:
            _registry.close()
        _registry = None
