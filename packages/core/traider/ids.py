"""Identifier helpers.

IDs are opaque, stable and collision-resistant. Instruments use a composite
``security+board`` key rather than the bare ticker, as required by the spec
(tickers are reused across boards and over time).
"""

from __future__ import annotations

import hashlib
import re
import uuid

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex
    return f"{prefix}_{raw}" if prefix else raw


def short_hash(*parts: object, length: int = 16) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(repr(part).encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()[:length]


def content_hash(payload: bytes | str, *, length: int = 32) -> str:
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:length]


def instrument_id(secid: str, board: str) -> str:
    """Stable key: ``secid:board`` normalised, hashed for URL safety."""
    normalized = f"{secid.strip().upper()}@{board.strip().upper()}"
    return "inst_" + short_hash(normalized, length=20)


def slug(value: str, *, max_length: int = 48) -> str:
    cleaned = _SLUG_RE.sub("-", value.strip().lower()).strip("-")
    return cleaned[:max_length] or "item"


def job_id() -> str:
    return new_id("job")


def account_id() -> str:
    return new_id("acc")


def model_id() -> str:
    return new_id("mdl")


def run_id() -> str:
    return new_id("run")


def experiment_id() -> str:
    return new_id("exp")


def manifest_id() -> str:
    return new_id("ds")


def universe_id() -> str:
    return new_id("uni")


def pipeline_id() -> str:
    return new_id("pipe")


def session_id() -> str:
    return new_id("replay")


def deployment_id() -> str:
    return new_id("dep")


def order_id() -> str:
    return new_id("ord")


def fill_id() -> str:
    return new_id("fill")


def entry_id() -> str:
    return new_id("led")


def event_id() -> str:
    return new_id("evt")


def intent_id() -> str:
    return new_id("intent")


def artifact_id() -> str:
    return new_id("art")


def connection_id() -> str:
    return new_id("bcs")


def snapshot_id() -> str:
    return new_id("snap")


def trial_id() -> str:
    return new_id("trial")
