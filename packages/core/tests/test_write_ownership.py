"""The single-writer lock must survive a restart but not a live twin.

Spec §7 «Не запускать одновременно dev и release» needs the lock to stop a
second *live* instance. The audit found the opposite failure: after
``docker compose up --force-recreate`` the container's pid space restarts at 1,
the app is often pid 7 again, and the lock file still names the previous pid 7.
``os.kill(pid, 0)`` succeeds, so the stale lock looked alive and every restart
died with ``WriteOwnershipError``.

The lock now records the kernel's process start time, which is unique per
process and differs for the next occupant of the same pid.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from traider import db as DB


def test_a_reused_pid_does_not_keep_a_stale_lock(data_dir: Path, monkeypatch) -> None:
    """This is the restart case: same pid, different process, lock must be freed."""
    lock_path = data_dir / "owner.lock"
    lock_path.write_text(f"{os.getpid()}:1700000000:boot-a:111", encoding="utf-8")
    monkeypatch.setattr(DB, "_process_identity", lambda pid: "boot-a:222")
    acquired = DB.acquire_write_ownership(data_dir)
    assert acquired == lock_path
    assert lock_path.read_text(encoding="utf-8").startswith(f"{os.getpid()}:")
    DB.release_write_ownership(acquired)


def test_a_live_twin_with_the_same_identity_keeps_the_lock(data_dir: Path) -> None:
    """Two live processes must still not share one data dir."""
    lock_path = data_dir / "owner.lock"
    identity = DB._process_identity(os.getpid())
    if not identity:
        pytest.skip("process identity is only available on Linux")
    lock_path.write_text(f"{os.getpid()}:1700000000:{identity}", encoding="utf-8")
    with pytest.raises(DB.WriteOwnershipError):
        DB.acquire_write_ownership(data_dir)


def test_an_old_style_lock_from_a_reused_pid_is_reclaimed(data_dir: Path, monkeypatch) -> None:
    """The container-restart case for locks written by the previous version."""
    lock_path = data_dir / "owner.lock"
    # pid:timestamp, no identity, and the process holding that pid now started
    # *after* the lock was written.
    lock_path.write_text(f"{os.getpid()}:1700000000", encoding="utf-8")
    monkeypatch.setattr(DB, "_process_start_epoch", lambda pid: 1700000500.0)
    acquired = DB.acquire_write_ownership(data_dir)
    assert acquired == lock_path
    DB.release_write_ownership(acquired)


def test_an_old_style_lock_from_the_same_process_stays_respected(data_dir: Path, monkeypatch) -> None:
    """An old lock written by *this* live process is not a restart artifact."""
    lock_path = data_dir / "owner.lock"
    lock_path.write_text(f"{os.getpid()}:1700000000", encoding="utf-8")
    monkeypatch.setattr(DB, "_process_start_epoch", lambda pid: 1600000000.0)
    with pytest.raises(DB.WriteOwnershipError):
        DB.acquire_write_ownership(data_dir)


def test_a_dead_pid_frees_the_lock(data_dir: Path) -> None:
    lock_path = data_dir / "owner.lock"
    lock_path.write_text("999999:1700000000:boot-a:1", encoding="utf-8")
    acquired = DB.acquire_write_ownership(data_dir)
    assert acquired == lock_path
    DB.release_write_ownership(acquired)
