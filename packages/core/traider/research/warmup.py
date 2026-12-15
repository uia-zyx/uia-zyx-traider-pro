"""Feature-cache warm-up: build the artifacts a training run will reuse.

This lives in the research layer (not in a router) because it is both an HTTP
endpoint and a ``feature_warmup`` job handler. Keeping the logic here means the
job and the route cannot drift apart, and ``research`` still never imports
``routers``.

Honesty rule: the summary reports the artifacts the cache *actually* created. A
second identical call returns an empty ``created`` list -- that is a cache hit,
not a no-op pretending to be work.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from ..cache import get_artifact_cache
from ..db import get_databases
from ..errors import FieldError, ValidationError
from ..jobs import register_handler
from ..timeutil import utc_now_iso
from . import features as F
from . import graph as G

WARMUP_IMPL_VERSION = "3"


@dataclass(slots=True)
class WarmupResult:
    dataset: str
    dataset_hash: str
    preset: str
    feature_ids: list[str]
    rows: int
    instruments: int
    warmup: int
    created: list[dict[str, Any]] = field(default_factory=list)
    cache: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "dataset_hash": self.dataset_hash,
            "preset": self.preset,
            "feature_ids": list(self.feature_ids),
            "rows": int(self.rows),
            "instruments": int(self.instruments),
            "warmup": int(self.warmup),
            "artifacts": list(self.created),
            "cache": dict(self.cache),
        }

    def to_job_result(self) -> dict[str, Any]:
        """Job payload: the route DTO shape plus the implementation version."""
        return {**self.to_dict(), "impl_version": WARMUP_IMPL_VERSION}


def artifact_ids() -> set[str]:
    """Current set of registered cache artifact ids."""
    rows = get_databases().models.query_all("SELECT artifact_id FROM cache_artifacts")
    return {str(row["artifact_id"]) for row in rows}


def cache_summary() -> dict[str, Any]:
    """Session counters plus the per-level aggregate, for a job result."""
    stats = get_artifact_cache().stats_dict()
    return {
        "session": stats.get("session", {}),
        "by_level": stats.get("by_level", {}),
        "total_bytes": stats.get("total_bytes", 0),
        "generated_at": utc_now_iso(),
    }


def resolve_graph(
    *, preset: str = "technical", graph_payload: dict[str, Any] | None = None
) -> G.FeatureGraph:
    """Load a graph from a payload, else expand a named preset."""
    if graph_payload:
        return G.FeatureGraph.from_dict(graph_payload)
    chosen = preset if preset in F.PRESETS else "technical"
    return G.preset_graph(chosen)


def assert_graph_runnable(graph: G.FeatureGraph) -> G.ValidationResult:
    """Validate a graph and raise a 422 carrying per-node field errors."""
    validation = G.validate_graph(graph)
    if not validation.ok:
        raise ValidationError(
            "граф признаков содержит ошибки: вычисление отменено",
            code="invalid_feature_graph",
            field_errors=[
                FieldError(field=f"graph.{issue.node_id}", message=issue.message, code=issue.code)
                for issue in validation.errors
            ],
            details={"graph_hash": validation.graph_hash},
        )
    return validation


def resolve_feature_ids(
    *,
    preset: str | None = None,
    feature_ids: Sequence[str] | None = None,
    fallback: Sequence[str] = (),
) -> list[str]:
    """Explicit ids win; else the preset; else ``fallback`` (e.g. graph output)."""
    if feature_ids:
        unknown = [fid for fid in feature_ids if fid not in F.FEATURE_SPECS]
        if unknown:
            raise ValidationError(
                f"неизвестные признаки: {', '.join(sorted(unknown))}",
                code="unknown_feature",
                field_errors=[
                    FieldError(field="feature_ids", message=fid, code="unknown") for fid in unknown
                ],
                details={"available": sorted(F.FEATURE_SPECS)},
            )
        return list(dict.fromkeys(str(fid) for fid in feature_ids))
    if fallback:
        return list(dict.fromkeys(str(fid) for fid in fallback))
    chosen = preset or "technical"
    if chosen not in F.PRESETS:
        raise ValidationError(
            f"неизвестный пресет признаков {chosen!r}",
            code="unknown_feature_preset",
            field_errors=[
                FieldError(field="preset", message=f"допустимо: {list(F.PRESETS)}", code="unknown")
            ],
        )
    return list(F.preset_features(chosen))


def warm_dataset_cache(
    *,
    dataset: str,
    preset: str = "technical",
    feature_ids: Sequence[str] | None = None,
    graph_payload: dict[str, Any] | None = None,
    horizon_bars: int = 3,
) -> WarmupResult:
    """Materialise the graph/features for ``dataset`` and report created artifacts."""
    if not dataset:
        raise ValidationError(
            "не выбран набор данных для прогрева кэша",
            code="no_dataset",
            field_errors=[FieldError(field="dataset", message="required", code="required")],
        )
    from .trainer import load_dataset_frame

    graph = resolve_graph(preset=preset, graph_payload=graph_payload)
    validation = assert_graph_runnable(graph)
    selected = resolve_feature_ids(
        preset=preset, feature_ids=feature_ids, fallback=validation.feature_ids
    )
    frame, dataset_hash, _manifest = load_dataset_frame(dataset)
    before = artifact_ids()
    observations = G.compute_graph(
        frame, graph, dataset_hash=dataset_hash, horizon=int(horizon_bars), use_cache=True
    )
    if observations.height == 0:
        raise ValidationError(
            "после warmup не осталось наблюдений: истории слишком мало",
            code="empty_observations",
            details={"warmup": validation.warmup, "rows": frame.height},
        )
    created = sorted(artifact_ids() - before)
    rows: list[dict[str, Any]] = []
    if created:
        placeholders = ",".join("?" for _ in created)
        rows = [
            {
                "artifact_id": str(row["artifact_id"]),
                "kind": str(row["kind"]),
                "size_bytes": int(row["size_bytes"] or 0),
            }
            for row in get_databases().models.query_all(
                f"SELECT artifact_id, kind, size_bytes FROM cache_artifacts "
                f"WHERE artifact_id IN ({placeholders}) ORDER BY created_at",
                tuple(created),
            )
        ]
    return WarmupResult(
        dataset=dataset,
        dataset_hash=dataset_hash,
        preset=str(graph.preset or preset),
        feature_ids=selected,
        rows=observations.height,
        instruments=int(observations["instrument_id"].n_unique()),
        warmup=validation.warmup,
        created=rows,
        cache=cache_summary(),
    )


def run_feature_warmup(ctx: Any) -> dict[str, Any]:
    """Job handler for kind ``feature_warmup``."""
    request = dict(getattr(ctx, "request", {}) or {})
    dataset = str(request.get("dataset") or request.get("manifest_id") or "").strip()
    if not dataset:
        raise ValidationError(
            "не выбран набор данных для прогрева кэша",
            code="no_dataset",
            field_errors=[FieldError(field="dataset", message="required", code="required")],
        )
    ctx.progress(0.05, stage="dataset", message="Чтение набора данных")
    ctx.check_cancelled()
    ctx.progress(0.35, stage="features", message="Расчёт признаков")
    graph_payload = request.get("graph") if isinstance(request.get("graph"), dict) else None
    result = warm_dataset_cache(
        dataset=dataset,
        preset=str(request.get("preset") or "technical"),
        feature_ids=request.get("feature_ids"),
        graph_payload=graph_payload,
        horizon_bars=int(request.get("horizon_bars") or 3),
    )
    ctx.check_cancelled()
    ctx.progress(1.0, stage="done", message="Кэш прогрет")
    return result.to_job_result()


def register() -> None:
    """Register the warm-up handler (idempotent)."""
    register_handler("feature_warmup", run_feature_warmup)


__all__ = [
    "WARMUP_IMPL_VERSION",
    "WarmupResult",
    "artifact_ids",
    "assert_graph_runnable",
    "cache_summary",
    "register",
    "resolve_feature_ids",
    "resolve_graph",
    "run_feature_warmup",
    "warm_dataset_cache",
]
