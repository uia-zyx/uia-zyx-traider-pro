"""Durable scheduler with a single owner.

Requirements from the spec: auto-refresh after a candle close accounting for
source delay; never re-run the same slot after a restart; do not use Redis.
Implementation: an APScheduler-style interval loop guarded by a durable lease
row, plus a ``scheduler_runs`` table keyed by ``(name, slot_key)`` so a slot is
executed at most once.

The lease makes "one owner of the schedule" explicit: a second process (dev +
production on the same data dir) cannot steal the schedule, and a crashed owner
is reclaimed only after the lease expires.
"""

from __future__ import annotations

import json
import os
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .config import get_settings
from .db import get_databases
from .timeutil import to_iso, utc_now

LEASE_SECONDS = 120
TICK_SECONDS = 15


@dataclass(frozen=True, slots=True)
class ScheduleSpec:
    name: str
    interval: timedelta
    callback: Callable[[], dict[str, Any] | None]
    description: str = ""
    enabled: bool = True
    align_to_minutes: bool = True


class LeaseLost(RuntimeError):
    pass


class Scheduler:
    def __init__(self) -> None:
        self.db = get_databases().jobs
        self.settings = get_settings()
        self._specs: dict[str, ScheduleSpec] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._owner = f"{socket.gethostname()}:{os.getpid()}"
        self._has_lease = False

    # -- registration ------------------------------------------------------
    def register(self, spec: ScheduleSpec) -> None:
        self._specs[spec.name] = spec

    def specs(self) -> list[dict[str, Any]]:
        return [
            {
                "name": spec.name,
                "interval_seconds": int(spec.interval.total_seconds()),
                "description": spec.description,
                "enabled": spec.enabled,
            }
            for spec in self._specs.values()
        ]

    # -- lease -------------------------------------------------------------
    def _try_acquire_lease(self) -> bool:
        now = utc_now()
        expires = now + timedelta(seconds=LEASE_SECONDS)
        with self.db.transaction() as tx:
            row = tx.execute(
                "SELECT owner_pid, expires_at FROM scheduler_leases WHERE name='main'"
            ).fetchone()
            if row is not None:
                try:
                    still_valid = _parse(row["expires_at"]) > now
                except ValueError:
                    still_valid = False
                if still_valid and row["owner_pid"] != os.getpid():
                    return False
                tx.execute(
                    "UPDATE scheduler_leases SET owner_pid=?, renewed_at=?, expires_at=?, payload=?"
                    " WHERE name='main'",
                    (os.getpid(), to_iso(now), to_iso(expires), json.dumps({"owner": self._owner})),
                )
                return True
            tx.execute(
                "INSERT INTO scheduler_leases(name, owner_pid, acquired_at, renewed_at, expires_at, payload)"
                " VALUES('main',?,?,?,?,?)",
                (os.getpid(), to_iso(now), to_iso(now), to_iso(expires), json.dumps({"owner": self._owner})),
            )
            return True

    def _renew(self) -> bool:
        now = utc_now()
        with self.db.transaction() as tx:
            cursor = tx.execute(
                "UPDATE scheduler_leases SET renewed_at=?, expires_at=? WHERE name='main' AND owner_pid=?",
                (to_iso(now), to_iso(now + timedelta(seconds=LEASE_SECONDS)), os.getpid()),
            )
            return (cursor.rowcount or 0) > 0

    def release(self) -> None:
        if not self._has_lease:
            return
        with self.db.transaction() as tx:
            tx.execute("DELETE FROM scheduler_leases WHERE name='main' AND owner_pid=?", (os.getpid(),))
        self._has_lease = False

    # -- slot bookkeeping --------------------------------------------------
    @staticmethod
    def slot_key(spec: ScheduleSpec, moment: datetime) -> str:
        epoch = int(moment.timestamp())
        step = int(spec.interval.total_seconds())
        return str((epoch // step) * step)

    def _already_ran(self, name: str, slot: str) -> bool:
        row = self.db.query_one(
            "SELECT ran_at FROM scheduler_runs WHERE name=? AND slot_key=?", (name, slot)
        )
        return row is not None

    def _mark_ran(self, name: str, slot: str, detail: dict[str, Any] | None = None) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO scheduler_runs(name, slot_key, ran_at, detail) VALUES(?,?,?,?)",
            (name, slot, to_iso(utc_now()), json.dumps(detail or {}, default=str)),
        )

    # -- loops -------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._has_lease = self._try_acquire_lease()
        self._thread = threading.Thread(target=self._loop, name="traider-scheduler", daemon=True)
        self._thread.start()

    def stop(self, *, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None
        self.release()

    def _loop(self) -> None:
        while not self._stop.wait(TICK_SECONDS):
            try:
                if not self._renew():
                    self._has_lease = False
                if not self._has_lease:
                    self._has_lease = self._try_acquire_lease()
                    if not self._has_lease:
                        continue
                self.tick()
            except Exception:  # noqa: BLE001 - scheduler must survive handler errors
                continue

    def tick(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Run every due slot exactly once. Returns execution records."""
        moment = now or datetime.now(UTC)
        executed: list[dict[str, Any]] = []
        for spec in self._specs.values():
            if not spec.enabled:
                continue
            slot = self.slot_key(spec, moment)
            if self._already_ran(spec.name, slot):
                continue
            # Only fire once the slot has actually elapsed, so a 5m schedule does
            # not run early in the current bucket.
            slot_start = datetime.fromtimestamp(int(slot), tz=UTC)
            if (moment - slot_start).total_seconds() < int(spec.interval.total_seconds()):
                continue
            try:
                result = spec.callback() or {}
                self._mark_ran(spec.name, slot, result)
                executed.append({"name": spec.name, "slot": slot, "result": result})
            except Exception as exc:  # noqa: BLE001
                self._mark_ran(spec.name, slot, {"error": str(exc)})
                executed.append({"name": spec.name, "slot": slot, "error": str(exc)})
        return executed

    def state(self) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM scheduler_leases WHERE name='main'")
        return {
            "owner": self._owner,
            "has_lease": self._has_lease,
            "lease": dict(row) if row else None,
            "schedules": self.specs(),
        }


def _parse(value: str) -> datetime:
    raw = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(raw)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


_scheduler: Scheduler | None = None
_lock = threading.Lock()


def get_scheduler() -> Scheduler:
    global _scheduler
    if _scheduler is None:
        with _lock:
            if _scheduler is None:
                scheduler = Scheduler()
                _install_default_schedules(scheduler)
                _scheduler = scheduler
    return _scheduler


def reset_scheduler() -> None:
    global _scheduler
    with _lock:
        if _scheduler is not None:
            _scheduler.stop()
        _scheduler = None


def _install_default_schedules(scheduler: Scheduler) -> None:
    """Default schedules. Callbacks are resolved lazily to avoid import cycles."""
    from .schedules_default import market_schedules

    for spec in market_schedules():
        scheduler.register(spec)
