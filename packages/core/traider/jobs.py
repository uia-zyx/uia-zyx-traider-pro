"""Job manager: durable jobs, SSE event log, cancellation and leases.

Design constraints from the spec:

* ``POST /api/v1/jobs`` returns ``202`` with ``job_id`` and ``events_url``;
* one heavy experiment at a time (``HEAVY_JOB_SLOTS``, default 1), while light
  jobs and manual trading are never blocked;
* SSE replays from ``Last-Event-ID`` so a reconnect is lossless, and the client
  can also fetch a snapshot;
* ``resume`` is a real re-run, never a claim that a checkpoint was restored;
* the scheduler holds a durable lease so a restart does not re-run work.

Execution model: a single in-process dispatcher thread owns heavy slots and a
thread pool runs light jobs. Trainers spawned by ``train_*`` kinds run in a
separate process (see :mod:`traider.trainer_runner`), keeping the API
responsive. Dispatch state is persisted, so after a crash ``running`` jobs are
reconciled to ``interrupted`` instead of silently vanishing.
"""

from __future__ import annotations

import json
import queue
import threading
import traceback
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .config import get_settings
from .db import Database, get_databases
from .errors import ConflictError, NotFoundError, TraiderError
from .ids import job_id as new_job_id
from .timeutil import utc_now, utc_now_iso

# ---------------------------------------------------------------------------
# Kinds and weights
# ---------------------------------------------------------------------------


class Weight(StrEnum):
    HEAVY = "heavy"
    LIGHT = "light"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"

    @property
    def terminal(self) -> bool:
        return self in {
            JobStatus.SUCCEEDED,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
            JobStatus.INTERRUPTED,
        }


@dataclass(frozen=True, slots=True)
class JobKind:
    name: str
    weight: Weight
    description: str


JOB_KINDS: dict[str, JobKind] = {
    "ai_news_scan": JobKind("ai_news_scan", Weight.LIGHT, "AI-агенты: новости и виртуальные заявки"),
    "market_discovery": JobKind(
        "market_discovery", Weight.LIGHT, "Обновить рынок: список инструментов MOEX"
    ),
    "data_sync": JobKind("data_sync", Weight.HEAVY, "Подготовить историю: инкрементальная загрузка баров"),
    "screener_run": JobKind("screener_run", Weight.HEAVY, "Исторический скринер с walk-forward"),
    "feature_warmup": JobKind("feature_warmup", Weight.HEAVY, "Прогреть кэш признаков"),
    "train_experiment": JobKind("train_experiment", Weight.HEAVY, "Обучить модель"),
    "rl_train": JobKind("rl_train", Weight.HEAVY, "Обучить RL-политику (PPO/SAC/TD3)"),
    "simulate": JobKind("simulate", Weight.LIGHT, "Быстрый прогон симуляции"),
    "replay_session": JobKind("replay_session", Weight.LIGHT, "Исторический replay"),
}

HEAVY_KINDS = {kind.name for kind in JOB_KINDS.values() if kind.weight is Weight.HEAVY}

#: Capabilities that are declared unavailable rather than faked.
UNAVAILABLE_KINDS: dict[str, str] = {}


def kind_of(name: str) -> JobKind:
    try:
        return JOB_KINDS[name]
    except KeyError:
        raise TraiderError(
            f"unknown job kind {name!r}",
            code="unknown_job_kind",
            status_code=422,
            field_errors=[
                {"field": "kind", "message": "unknown job kind", "code": "unknown"}
            ],  # type: ignore[list-item]
        ) from None


# ---------------------------------------------------------------------------
# Progress reporting handle passed to handlers
# ---------------------------------------------------------------------------


class JobCancelled(Exception):
    """Raised inside a handler when cancellation was requested."""


@dataclass(slots=True)
class JobContext:
    job_id: str
    kind: str
    request: dict[str, Any]
    db: Database
    _last_progress: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # -- cancellation ------------------------------------------------------
    def cancellation_requested(self) -> bool:
        row = self.db.query_one("SELECT cancelled FROM jobs WHERE job_id=?", (self.job_id,))
        return bool(row and row["cancelled"])

    def check_cancelled(self) -> None:
        if self.cancellation_requested():
            raise JobCancelled()

    # -- progress ----------------------------------------------------------
    def progress(self, value: float, *, stage: str = "", message: str = "") -> None:
        clamped = max(0.0, min(1.0, float(value)))
        with self._lock:
            self.db.execute(
                "UPDATE jobs SET progress=?, stage=?, message=?, heartbeat_at=? WHERE job_id=?",
                (clamped, stage, message, utc_now_iso(), self.job_id),
            )
        from .research.audit import record
        record("stage",stage=stage,progress=clamped)
        self._last_progress = clamped

    def log(self, message: str, *, level: str = "info") -> None:
        self.db.execute(
            "INSERT INTO job_logs(job_id, level, message, created_at) VALUES(?,?,?,?)",
            (self.job_id, level, message, utc_now_iso()),
        )
        if level in {"warn", "error", "info"}:
            self.emit("log", {"level": level, "message": message})

    def emit(self, event_type: str, payload: dict[str, Any] | None = None) -> int:
        cursor = self.db.execute(
            "INSERT INTO job_events(job_id, event_type, payload, created_at) VALUES(?,?,?,?)",
            (
                self.job_id,
                event_type,
                json.dumps(payload or {}, ensure_ascii=False, default=str),
                utc_now_iso(),
            ),
        )
        return int(cursor.lastrowid or 0)


# ---------------------------------------------------------------------------
# Handler registry
# ---------------------------------------------------------------------------

Handler = Callable[[JobContext], dict[str, Any] | None]

_handlers: dict[str, Handler] = {}
_handlers_lock = threading.Lock()


def register_handler(kind: str, handler: Handler) -> None:
    with _handlers_lock:
        _handlers[kind] = handler


def get_handler(kind: str) -> Handler:
    with _handlers_lock:
        handler = _handlers.get(kind)
    if handler is None:
        raise TraiderError(
            f"job kind {kind!r} has no registered handler yet",
            code="handler_unavailable",
            status_code=503,
            retryable=True,
        )
    return handler


def registered_kinds() -> dict[str, bool]:
    with _handlers_lock:
        return {kind: kind in _handlers for kind in JOB_KINDS}


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


class JobManager:
    """Durable job queue with one heavy slot and a light pool."""

    def __init__(self, db: Database | None = None, *, light_workers: int = 2) -> None:
        self.db = db or get_databases().jobs
        self.settings = get_settings()
        self._heavy_slots = max(1, self.settings.heavy_job_slots)
        self._light_workers = max(1, light_workers)
        self._lock = threading.RLock()
        self._wakeup = threading.Condition(self._lock)
        self._running: dict[str, threading.Thread] = {}
        self._queues: dict[str, queue.Queue[str]] = {
            Weight.HEAVY.value: queue.Queue(),
            Weight.LIGHT.value: queue.Queue(),
        }
        self._stop = threading.Event()
        self._started = False
        self._dispatcher: threading.Thread | None = None
        self._light_pool: list[threading.Thread] = []

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop.clear()
            self._recover_interrupted()
            self._dispatcher = threading.Thread(
                target=self._dispatch_loop, name="traider-heavy-dispatcher", daemon=True
            )
            self._dispatcher.start()
            for index in range(self._light_workers):
                worker = threading.Thread(
                    target=self._light_loop, name=f"traider-light-{index}", daemon=True
                )
                worker.start()
                self._light_pool.append(worker)
        self._requeue_pending()

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop.set()
        with self._wakeup:
            self._wakeup.notify_all()
        for thread in [*self._light_pool, self._dispatcher]:
            if thread is not None and thread.is_alive():
                thread.join(timeout=timeout)
        with self._lock:
            self._started = False

    def _recover_interrupted(self) -> None:
        """Jobs left ``running`` by a crashed process must not look alive."""
        now = utc_now_iso()
        with self.db.transaction() as tx:
            rows = tx.execute(
                "SELECT job_id FROM jobs WHERE status IN (?,?)",
                (JobStatus.RUNNING.value, JobStatus.QUEUED.value),
            ).fetchall()
            tx.execute(
                "UPDATE jobs SET status=?, finished_at=?, message=? WHERE status=?",
                (
                    JobStatus.INTERRUPTED.value,
                    now,
                    "Процесс был остановлен до завершения задачи",
                    JobStatus.RUNNING.value,
                ),
            )
        for row in rows:
            self._append_event(
                row["job_id"],
                "interrupted",
                {"message": "Процесс был остановлен до завершения задачи"},
            )

    def _requeue_pending(self) -> None:
        rows = self.db.query_all(
            "SELECT job_id, kind FROM jobs WHERE status=? ORDER BY priority, created_at",
            (JobStatus.QUEUED.value,),
        )
        for row in rows:
            self._enqueue(row["job_id"], row["kind"])

    # -- submission --------------------------------------------------------
    def submit(
        self,
        kind: str,
        request: dict[str, Any] | None = None,
        *,
        priority: int = 100,
        idempotency_key: str | None = None,
        request_id: str = "",
        resume_of: str | None = None,
    ) -> dict[str, Any]:
        meta = kind_of(kind)
        if kind in {"rl_train", "train_experiment"}:
            from .research.registry import require_active_algorithm
            raw = request or {}
            names = raw.get("algorithms") or [raw.get("algorithm")]
            if isinstance(names, list):
                for name in names:
                    if isinstance(name, str):
                        require_active_algorithm(name)
            if isinstance(raw.get("algorithm"), str):
                require_active_algorithm(raw["algorithm"])
        job = new_job_id()
        now = utc_now_iso()
        payload = json.dumps(request or {}, ensure_ascii=False, default=str)
        with self.db.transaction() as tx:
            if idempotency_key:
                existing = tx.execute(
                    "SELECT job_id FROM jobs WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if existing is not None:
                    row = tx.execute("SELECT * FROM jobs WHERE job_id=?", (existing["job_id"],)).fetchone()
                    return self._serialize(row)
            tx.execute(
                """
                INSERT INTO jobs(job_id, kind, status, weight, priority, request, idempotency_key,
                                 resume_of, created_at, request_id, progress, stage, message)
                VALUES(?,?,?,?,?,?,?,?,?,?,0.0,'queued','В очереди')
                """,
                (
                    job,
                    kind,
                    JobStatus.QUEUED.value,
                    meta.weight.value,
                    priority,
                    payload,
                    idempotency_key,
                    resume_of,
                    now,
                    request_id,
                ),
            )
        self._append_event(job, "queued", {"kind": kind, "weight": meta.weight.value})
        self._enqueue(job, kind)
        return self.get(job)

    def _append_event(self, job: str, event_type: str, payload: dict[str, Any]) -> int:
        cursor = self.db.execute(
            "INSERT INTO job_events(job_id, event_type, payload, created_at) VALUES(?,?,?,?)",
            (job, event_type, json.dumps(payload, ensure_ascii=False, default=str), utc_now_iso()),
        )
        return int(cursor.lastrowid or 0)

    def _enqueue(self, job: str, kind: str) -> None:
        meta = kind_of(kind)
        self._queues[meta.weight.value].put(job)
        with self._wakeup:
            self._wakeup.notify_all()

    # -- dispatch ----------------------------------------------------------
    def _dispatch_loop(self) -> None:
        while not self._stop.is_set():
            with self._wakeup:
                while not self._stop.is_set() and not self._heavy_idle_slot():
                    self._wakeup.wait(timeout=0.5)
            if self._stop.is_set():
                return
            try:
                job = self._queues[Weight.HEAVY.value].get(timeout=0.5)
            except queue.Empty:
                continue
            with self._lock:
                if len(self._running) >= self._heavy_slots:
                    # Slot was taken while popping; put the job back.
                    self._queues[Weight.HEAVY.value].put(job)
                    continue
            self._start_worker(job)

    def _heavy_idle_slot(self) -> bool:
        heavy_running = sum(
            1
            for job, thread in self._running.items()
            if thread.is_alive() and self._job_weight(job) is Weight.HEAVY
        )
        return heavy_running < self._heavy_slots

    def _job_weight(self, job: str) -> Weight:
        row = self.db.query_one("SELECT weight FROM jobs WHERE job_id=?", (job,))
        if row is None:
            return Weight.LIGHT
        return Weight(row["weight"])

    def _light_loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._queues[Weight.LIGHT.value].get(timeout=0.5)
            except queue.Empty:
                continue
            self._run_job(job)

    def _start_worker(self, job: str) -> None:
        thread = threading.Thread(target=self._run_job, args=(job,), name=f"traider-{job}", daemon=True)
        with self._lock:
            self._running[job] = thread
        thread.start()

    def _run_job(self, job: str) -> None:
        row = self.db.query_one("SELECT * FROM jobs WHERE job_id=?", (job,))
        if row is None:
            return
        if row["status"] != JobStatus.QUEUED.value:
            with self._lock:
                self._running.pop(job, None)
            return
        kind = row["kind"]
        request = json.loads(row["request"] or "{}")
        ctx = JobContext(job_id=job, kind=kind, request=request, db=self.db)
        started = utc_now_iso()
        with self.db.transaction() as tx:
            tx.execute(
                "UPDATE jobs SET status=?, started_at=?, heartbeat_at=?, attempts=attempts+1,"
                " stage='Запуск', message='Выполняется', owner_pid=? WHERE job_id=?",
                (JobStatus.RUNNING.value, started, started, _pid(), job),
            )
        self._append_event(job, "started", {"kind": kind})
        try:
            handler = get_handler(kind)
            from .research.audit import trace
            with trace(ctx):
                result = handler(ctx) or {}
                if ctx.cancellation_requested():
                    raise JobCancelled()
        except JobCancelled:
            finished = utc_now_iso()
            with self.db.transaction() as tx:
                tx.execute(
                    "UPDATE jobs SET status=?, finished_at=?, message=? WHERE job_id=?",
                    (JobStatus.CANCELLED.value, finished, "Отменено пользователем", job),
                )
            self._append_event(job, "cancelled", {"message": "Отменено пользователем"})
        except TraiderError as exc:
            self._fail(
                job,
                exc.message,
                code=exc.code,
                detail={"retryable": exc.retryable, **(exc.details or {})},
            )
        except Exception as exc:  # noqa: BLE001 - boundary of the job runner
            self._fail(
                job,
                f"{type(exc).__name__}: {exc}",
                code="job_failed",
                detail={"traceback": traceback.format_exc()},
            )
        else:
            finished = utc_now_iso()
            with self.db.transaction() as tx:
                tx.execute(
                    "UPDATE jobs SET status=?, finished_at=?, progress=1.0, result=?, stage='Готово',"
                    " message='Завершено' WHERE job_id=?",
                    (
                        JobStatus.SUCCEEDED.value,
                        finished,
                        json.dumps(result, ensure_ascii=False, default=str),
                        job,
                    ),
                )
            self._append_event(job, "succeeded", {"result": result})
        finally:
            with self._lock:
                self._running.pop(job, None)
            with self._wakeup:
                self._wakeup.notify_all()

    def _fail(self, job: str, message: str, *, code: str, detail: dict[str, Any] | None = None) -> None:
        finished = utc_now_iso()
        error = json.dumps(
            {"code": code, "message": message, **(detail or {})},
            ensure_ascii=False,
            default=str,
        )
        with self.db.transaction() as tx:
            tx.execute(
                "UPDATE jobs SET status=?, finished_at=?, error=?, message=? WHERE job_id=?",
                (JobStatus.FAILED.value, finished, error, message[:500], job),
            )
        self._append_event(job, "failed", {"code": code, "message": message})

    # -- queries -----------------------------------------------------------
    def get(self, job: str) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM jobs WHERE job_id=?", (job,))
        if row is None:
            raise NotFoundError(f"job {job} not found", code="job_not_found")
        return self._serialize(row)

    def snapshot(self, job: str) -> dict[str, Any]:
        """Full reconnect payload: job state + replays tail of the event log."""
        data = self.get(job)
        data["events"] = self.events_after(job, last_event_id=0, limit=200)
        return data

    def list(
        self,
        *,
        status: str | None = None,
        kind: str | None = None,
        kinds: list[str] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status=?")
            params.append(status)
        if kind:
            clauses.append("kind=?")
            params.append(kind)
        if kinds:
            # One IN clause keeps the ordering and the cursor shared across the
            # whole multi-kind list instead of merging two independent offsets.
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"kind IN ({placeholders})")
            params.extend(kinds)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        total = int(self.db.scalar(f"SELECT COUNT(*) FROM jobs{where}", params) or 0)
        rows = self.db.query_all(
            f"SELECT * FROM jobs{where} ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
        return [self._serialize(row) for row in rows], total

    def active(self) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            "SELECT * FROM jobs WHERE status IN (?,?) ORDER BY priority, created_at",
            (JobStatus.QUEUED.value, JobStatus.RUNNING.value),
        )
        return [self._serialize(row) for row in rows]

    def events_after(self, job: str, *, last_event_id: int, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            "SELECT seq, event_type, payload, created_at FROM job_events"
            " WHERE job_id=? AND seq>? ORDER BY seq LIMIT ?",
            (job, last_event_id, limit),
        )
        events: list[dict[str, Any]] = []
        for row in rows:
            events.append(
                {
                    "seq": row["seq"],
                    "id": str(row["seq"]),
                    "event": row["event_type"],
                    "data": json.loads(row["payload"] or "{}"),
                    "created_at": row["created_at"],
                }
            )
        return events

    def iter_events(
        self, job: str, *, last_event_id: int = 0, poll_seconds: float = 0.4, max_seconds: float = 600.0
    ) -> Iterator[dict[str, Any]]:
        """Blocking SSE iterator: replays then follows, ending on terminal state."""
        cursor = last_event_id
        deadline = utc_now().timestamp() + max_seconds
        while True:
            events = self.events_after(job, last_event_id=cursor)
            for event in events:
                cursor = int(event["seq"])
                yield event
            state = self.get(job)
            if state["status"] in {status.value for status in JobStatus if status.terminal}:
                if not events:
                    yield {
                        "seq": cursor,
                        "id": str(cursor),
                        "event": "done",
                        "data": {"status": state["status"]},
                        "created_at": utc_now_iso(),
                    }
                return
            if utc_now().timestamp() > deadline:
                return
            if not events:
                self._stop.wait(poll_seconds)

    # -- control -----------------------------------------------------------
    def cancel(self, job: str) -> dict[str, Any]:
        state = self.get(job)
        if state["status"] in {status.value for status in JobStatus if status.terminal}:
            return state
        with self.db.transaction() as tx:
            tx.execute("UPDATE jobs SET cancelled=1, message=? WHERE job_id=?", ("Запрошена отмена", job))
            tx.execute(
                "UPDATE jobs SET status=?, finished_at=?, message=? WHERE job_id=? AND status=?",
                (
                    JobStatus.CANCELLED.value,
                    utc_now_iso(),
                    "Отменено до запуска",
                    job,
                    JobStatus.QUEUED.value,
                ),
            )
        self._append_event(job, "cancel_requested", {"message": "Запрошена отмена"})
        return self.get(job)

    def resume(self, job: str, *, request_id: str = "") -> dict[str, Any]:
        """Start a *new* job repeating the request of ``job``.

        Deliberately not called "restore": unless the trainer wrote a verified
        checkpoint this is a full re-run (``warm_restart``).
        """
        state = self.get(job)
        if state["status"] not in {
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
            JobStatus.INTERRUPTED.value,
            JobStatus.SUCCEEDED.value,
        }:
            raise ConflictError(
                "only finished jobs can be repeated",
                code="job_not_finished",
                details={"status": state["status"]},
            )
        return self.submit(
            state["kind"],
            state["request"],
            priority=int(state.get("priority", 100)),
            request_id=request_id,
            resume_of=job,
        )

    def log_tail(self, job: str, *, limit: int = 500) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            "SELECT level, message, created_at FROM job_logs WHERE job_id=? ORDER BY seq DESC LIMIT ?",
            (job, limit),
        )
        return [dict(row) for row in reversed(rows)]

    # -- serialization -----------------------------------------------------
    def _serialize(self, row: Any) -> dict[str, Any]:
        if row is None:
            raise NotFoundError("job not found", code="job_not_found")
        data = dict(row)
        data["request"] = json.loads(data.get("request") or "{}")
        result_raw = data.get("result")
        data["result"] = json.loads(result_raw) if result_raw else None
        error_raw = data.get("error")
        data["error"] = json.loads(error_raw) if error_raw else None
        data["cancelled"] = bool(data.get("cancelled"))
        data["events_url"] = f"/api/v1/jobs/{data['job_id']}/events"
        data["terminal"] = data["status"] in {status.value for status in JobStatus if status.terminal}
        return data


def _pid() -> int:
    import os

    return os.getpid()


# ---------------------------------------------------------------------------
# Process-wide singleton
# ---------------------------------------------------------------------------

_manager: JobManager | None = None
_manager_lock = threading.Lock()


def get_job_manager() -> JobManager:
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                _manager = JobManager()
    return _manager


def reset_job_manager() -> None:
    global _manager
    with _manager_lock:
        if _manager is not None:
            _manager.stop()
        _manager = None
