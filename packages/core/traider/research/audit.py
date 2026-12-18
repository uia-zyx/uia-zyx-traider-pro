"""Append-only per-job training trace. Never serialize requests, headers or exceptions."""

import json
import logging
import math
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from ..config import get_settings
from ..timeutil import utc_now_iso

_current = ContextVar("training_audit", default=None)
logger = logging.getLogger(__name__)


def path_for(job_id: str) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", job_id):
        raise ValueError("invalid job identifier")
    return get_settings().data_dir / "training_logs" / f"{job_id}.jsonl"


def clean(value):
    if isinstance(value, dict):
        return {
            str(k): clean(v)
            for k, v in value.items()
            if not re.search("password|token|secret|api_key|authorization", str(k), re.I)
        }
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if hasattr(value, "tolist"):
        return clean(value.tolist())
    return value


def active():
    return _current.get() is not None


def record(event, **fields):
    state = _current.get()
    if state is None:
        return
    state["seq"] += 1
    row = dict(
        at=utc_now_iso(),
        seq=state["seq"],
        elapsed_s=round(time.monotonic() - state["start"], 4),
        event=event,
        **fields,
    )
    stream = state["stream"]
    try:
        stream.write(
            json.dumps(clean(row), ensure_ascii=False, allow_nan=False, default=str, separators=(",", ":"))
            + "\n"
        )
        if state["seq"] % 128 == 0 or event in ("fold", "checkpoint", "stage"):
            stream.flush()
    except (OSError, ValueError, TypeError):
        if not state["failed"]:
            logger.exception("Training trace incomplete")
        state["failed"] = True


def check_cancelled():
    state = _current.get()
    if state is not None:
        state["ctx"].check_cancelled()


def message(value):
    state = _current.get()
    if state is not None:
        state["ctx"].log(value)


def summary(phase, metrics, **fields):
    keys = (
        "net_pnl",
        "net_pnl_pct",
        "turnover",
        "fees_paid",
        "commission_paid",
        "slippage_paid",
        "trade_count",
        "max_drawdown",
        "decisions",
        "trading_rules",
        "rank_ic",
        "curriculum",
    )
    stats = {k: metrics[k] for k in keys if k in metrics}
    record(phase, **fields, metrics=stats)
    if active():
        _current.get()["ctx"].log(
            f"{'Проверка' if phase == 'fold' else 'Контроль'} · {fields.get('algorithm', '')} "
            f"· результат {float(stats.get('net_pnl_pct') or 0):+.2%} · сделок {stats.get('trade_count', '—')} "
            f"· расходы {stats.get('fees_paid', '—')} ₽"
        )


@contextmanager
def trace(ctx):
    if ctx.kind not in ("train_experiment", "rl_train"):
        yield
        return
    path = path_for(ctx.job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        state = dict(seq=0, start=time.monotonic(), stream=stream, ctx=ctx, failed=False)
        token = _current.set(state)
        try:
            record("start", job=ctx.job_id, kind=ctx.kind)
            yield
        except BaseException as exc:
            record("interrupted", error_type=type(exc).__name__, code=getattr(exc, "code", None))
            raise
        else:
            record("complete", incomplete=state["failed"])
        finally:
            _current.reset(token)
            if state["failed"]:
                ctx.log("Часть диагностического журнала не записана", level="warn")
