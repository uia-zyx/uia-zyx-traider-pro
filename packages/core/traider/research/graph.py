"""Feature graph: nodes, edges, validation, deterministic hash, execution.

Canonical pipeline topology::

    Source -> Resample -> Indicators -> Normalize -> Assemble -> ModelInput

with a **separate** ``Label`` branch reachable only from ``Source``. The label
branch computes train/eval targets; it must never reach ``ModelInput``.

Validation is per-node and returns structured errors so the graph inspector can
point at a node instead of showing a wall of text. The rules that matter:

* unknown node types and cycles are errors;
* a missing ``warmup`` on a window node is an error (the model would otherwise
  see partially warmed statistics);
* a ``Label`` node feeding the observation path is an **error**, not a warning;
* unit/shape mismatches are reported per edge.

:func:`compute_graph` executes topologically and is cached by
``CacheKey(level="feature", graph_hash=...)``; the builder is not called twice.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Literal

import polars as pl

from ..cache import CacheKey, get_artifact_cache
from ..errors import ValidationError
from . import features as F

#: Bump when execution semantics change (part of the cache key).
GRAPH_IMPL_VERSION = "3"

NodeKind = Literal["Source", "Resample", "Indicators", "Normalize", "Assemble", "ModelInput", "Label"]
NODE_KINDS: tuple[str, ...] = (
    "Source",
    "Resample",
    "Indicators",
    "Normalize",
    "Assemble",
    "ModelInput",
    "Label",
)

#: The observation path, in canonical order. Every graph must contain exactly
#: one node of each of the first five, plus one ModelInput sink and (optionally)
#: one Label node on its own branch.
OBSERVATION_PATH: tuple[str, ...] = (
    "Source",
    "Resample",
    "Indicators",
    "Normalize",
    "Assemble",
    "ModelInput",
)

LABEL_NODE = "Label"

#: Families an edge may carry; ``bars``/``bars_resampled`` are one family (a
#: resampled bar is still a bar), while features/matrix/labels are distinct.
UNIT_FAMILIES: dict[str, str] = {
    "bars": "bars",
    "bars_resampled": "bars",
    "features": "features",
    "features_normalized": "features",
    "matrix": "matrix",
    "labels": "labels",
}

#: What each node kind is allowed to *consume*. ``units`` on a node declares its
#: output family, so an edge is valid iff ``source.units`` family equals the
#: family this kind accepts.
ACCEPTS: dict[str, str] = {
    "Source": "",
    "Resample": "bars",
    "Indicators": "bars",
    "Normalize": "features",
    "Assemble": "features",
    "ModelInput": "matrix",
    "Label": "bars",
}


@dataclass(frozen=True, slots=True)
class GraphNode:
    node_id: str
    kind: str
    label: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    warmup: int | None = None
    inputs: tuple[str, ...] = ()
    units: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "label": self.label,
            "params": dict(self.params),
            "warmup": self.warmup,
            "inputs": list(self.inputs),
            "units": self.units,
        }


@dataclass(frozen=True, slots=True)
class GraphEdge:
    from_node: str
    to_node: str
    units: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"from": self.from_node, "to": self.to_node, "units": self.units}


@dataclass(frozen=True, slots=True)
class FeatureGraph:
    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...]
    preset: str = "custom"
    version: int = 1

    def node(self, node_id: str) -> GraphNode | None:
        for node in self.nodes:
            if node.node_id == node_id:
                return node
        return None

    def by_kind(self, kind: str) -> list[GraphNode]:
        return [node for node in self.nodes if node.kind == kind]

    def to_dict(self) -> dict[str, Any]:
        return {
            "preset": self.preset,
            "version": self.version,
            "nodes": [node.to_dict() for node in self.nodes],
            "edges": [edge.to_dict() for edge in self.edges],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> FeatureGraph:
        if not isinstance(payload, dict):
            raise ValidationError(
                "граф должен быть объектом с полями nodes и edges",
                code="invalid_graph",
                field_errors=[{"field": "graph", "message": "not an object", "code": "invalid"}],
            )
        raw_nodes = payload.get("nodes") or []
        raw_edges = payload.get("edges") or []
        nodes: list[GraphNode] = []
        for index, raw in enumerate(raw_nodes):
            if not isinstance(raw, dict):
                raise ValidationError(
                    "узел графа должен быть объектом",
                    code="invalid_graph",
                    field_errors=[
                        {"field": f"graph.nodes[{index}]", "message": "not an object", "code": "invalid"}
                    ],
                )
            node_id = str(raw.get("node_id") or raw.get("id") or f"n{index}")
            kind = str(raw.get("kind") or raw.get("type") or "")
            warmup = raw.get("warmup")
            nodes.append(
                GraphNode(
                    node_id=node_id,
                    kind=kind,
                    label=str(raw.get("label") or ""),
                    params=dict(raw.get("params") or {}),
                    warmup=int(warmup) if warmup is not None else None,
                    inputs=tuple(str(item) for item in (raw.get("inputs") or ())),
                    units=str(raw.get("units") or ""),
                )
            )
        edges: list[GraphEdge] = []
        for index, raw in enumerate(raw_edges):
            if not isinstance(raw, dict):
                raise ValidationError(
                    "ребро графа должно быть объектом",
                    code="invalid_graph",
                    field_errors=[
                        {"field": f"graph.edges[{index}]", "message": "not an object", "code": "invalid"}
                    ],
                )
            edges.append(
                GraphEdge(
                    from_node=str(raw.get("from") or raw.get("source") or ""),
                    to_node=str(raw.get("to") or raw.get("target") or ""),
                    units=str(raw.get("units") or ""),
                )
            )
        return cls(
            nodes=tuple(nodes),
            edges=tuple(edges),
            preset=str(payload.get("preset") or "custom"),
            version=int(payload.get("version") or 1),
        )


@dataclass(frozen=True, slots=True)
class NodeIssue:
    node_id: str
    code: str
    message: str
    severity: str = "error"

    def to_dict(self) -> dict[str, str]:
        return {
            "node_id": self.node_id,
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
        }


@dataclass(frozen=True, slots=True)
class ValidationResult:
    ok: bool
    errors: tuple[NodeIssue, ...] = ()
    warnings: tuple[NodeIssue, ...] = ()
    order: tuple[str, ...] = ()
    warmup: int = 0
    feature_ids: tuple[str, ...] = ()
    graph_hash: str = ""
    label_isolated: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "errors": [issue.to_dict() for issue in self.errors],
            "warnings": [issue.to_dict() for issue in self.warnings],
            "order": list(self.order),
            "warmup": self.warmup,
            "feature_ids": list(self.feature_ids),
            "graph_hash": self.graph_hash,
            "label_isolated": self.label_isolated,
        }


# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------


def _preset_graph(preset: str) -> FeatureGraph:
    feature_ids = list(F.preset_features(preset))
    warmup = F.warmup_of(feature_ids)
    nodes: list[GraphNode] = [
        GraphNode("source", "Source", "Бары MOEX", {"interval_min": 5}, 0, (), "bars"),
        GraphNode(
            "resample",
            "Resample",
            "Ресемплинг",
            {"interval_min": 5},
            0,
            ("source",),
            "bars_resampled",
        ),
        GraphNode(
            "indicators",
            "Indicators",
            f"Индикаторы ({preset})",
            {"preset": preset, "features": feature_ids},
            warmup,
            ("resample",),
            "features",
        ),
        GraphNode(
            "normalize",
            "Normalize",
            "Нормализация",
            {"method": "zscore", "fit": "train_only"},
            warmup,
            ("indicators",),
            "features_normalized",
        ),
        GraphNode(
            "assemble",
            "Assemble",
            "Сборка матрицы",
            {"drop_non_finite": True},
            warmup,
            ("normalize",),
            "matrix",
        ),
        GraphNode(
            "model_input",
            "ModelInput",
            "Вход модели",
            {"task": "ranking"},
            warmup,
            ("assemble",),
            "matrix",
        ),
        GraphNode(
            "label",
            "Label",
            "Метка (только train/eval)",
            {"horizon_bars": 3, "kind": "forward_return"},
            warmup,
            ("source",),
            "labels",
        ),
    ]
    edges = [
        GraphEdge("source", "resample", "bars"),
        GraphEdge("resample", "indicators", "bars_resampled"),
        GraphEdge("indicators", "normalize", "features"),
        GraphEdge("normalize", "assemble", "features_normalized"),
        GraphEdge("assemble", "model_input", "matrix"),
        GraphEdge("source", "label", "bars"),
    ]
    return FeatureGraph(nodes=tuple(nodes), edges=tuple(edges), preset=preset)


GRAPH_PRESETS: dict[str, FeatureGraph] = {preset: _preset_graph(preset) for preset in F.PRESETS}


def preset_graph(preset: str = "basic") -> FeatureGraph:
    graph = GRAPH_PRESETS.get(preset)
    if graph is None:
        raise ValidationError(
            f"неизвестный пресет графа: {preset!r}",
            code="unknown_graph_preset",
            field_errors=[{"field": "preset", "message": f"допустимо: {list(F.PRESETS)}", "code": "unknown"}],
        )
    return graph


# ---------------------------------------------------------------------------
# Hash
# ---------------------------------------------------------------------------


def graph_hash(graph: FeatureGraph) -> str:
    """Deterministic hash of the graph definition plus the implementation version."""
    material = json.dumps(
        {
            "impl": GRAPH_IMPL_VERSION,
            "features_impl": F.FEATURES_IMPL_VERSION,
            "preset": graph.preset,
            "nodes": [
                {
                    "node_id": node.node_id,
                    "kind": node.kind,
                    "params": node.params,
                    "warmup": node.warmup,
                    "inputs": list(node.inputs),
                    "units": node.units,
                }
                for node in sorted(graph.nodes, key=lambda item: item.node_id)
            ],
            "edges": sorted([edge.from_node, edge.to_node] for edge in graph.edges),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _outgoing(edges: Iterable[GraphEdge]) -> dict[str, list[GraphEdge]]:
    result: dict[str, list[GraphEdge]] = {}
    for edge in edges:
        result.setdefault(edge.from_node, []).append(edge)
    return result


def _incoming(edges: Iterable[GraphEdge]) -> dict[str, list[GraphEdge]]:
    result: dict[str, list[GraphEdge]] = {}
    for edge in edges:
        result.setdefault(edge.to_node, []).append(edge)
    return result


def _reachable_from(start: str, outgoing: dict[str, list[GraphEdge]]) -> set[str]:
    seen: set[str] = set()
    stack = [start]
    while stack:
        current = stack.pop()
        for edge in outgoing.get(current, ()):  # noqa: B905 - tuple default is fine
            if edge.to_node not in seen:
                seen.add(edge.to_node)
                stack.append(edge.to_node)
    return seen


def _ancestors_of(target: str, incoming: dict[str, list[GraphEdge]]) -> set[str]:
    seen: set[str] = set()
    stack = [target]
    while stack:
        current = stack.pop()
        for edge in incoming.get(current, ()):  # noqa: B905
            if edge.from_node not in seen:
                seen.add(edge.from_node)
                stack.append(edge.from_node)
    return seen


def _topological_order(
    graph: FeatureGraph,
) -> tuple[tuple[str, ...], list[NodeIssue]]:
    """Kahn's algorithm; returns ``(order, errors)`` where errors carry cycles."""
    ids = [node.node_id for node in graph.nodes]
    indegree = {node_id: 0 for node_id in ids}
    outgoing = _outgoing(graph.edges)
    for edge in graph.edges:
        if edge.to_node in indegree:
            indegree[edge.to_node] += 1
    ready = sorted(node_id for node_id, degree in indegree.items() if degree == 0)
    order: list[str] = []
    while ready:
        current = ready.pop(0)
        order.append(current)
        for edge in sorted(outgoing.get(current, ()), key=lambda item: item.to_node):
            indegree[edge.to_node] -= 1
            if indegree[edge.to_node] == 0:
                ready.append(edge.to_node)
        ready.sort()
    if len(order) != len(ids):
        cycle_nodes = sorted(set(ids) - set(order))
        issues = [
            NodeIssue(
                node_id=node_id,
                code="cycle_detected",
                message="Узел участвует в цикле: граф должен быть ациклическим",
            )
            for node_id in cycle_nodes
        ]
        return tuple(order), issues
    return tuple(order), []


def validate_graph(graph: FeatureGraph) -> ValidationResult:
    """Per-node validation of a feature graph."""
    errors: list[NodeIssue] = []
    warnings: list[NodeIssue] = []
    by_id = {node.node_id: node for node in graph.nodes}

    if not graph.nodes:
        errors.append(NodeIssue("graph", "empty_graph", "Граф не содержит узлов"))
        return ValidationResult(ok=False, errors=tuple(errors), warnings=tuple(warnings))

    # -- duplicate ids ----------------------------------------------------
    seen_ids: set[str] = set()
    for node in graph.nodes:
        if node.node_id in seen_ids:
            errors.append(
                NodeIssue(node.node_id, "duplicate_node", f"Идентификатор узла {node.node_id!r} повторяется")
            )
        seen_ids.add(node.node_id)

    # -- unknown kinds ----------------------------------------------------
    for node in graph.nodes:
        if node.kind not in NODE_KINDS:
            errors.append(
                NodeIssue(
                    node.node_id,
                    "unknown_node_type",
                    f"Неизвестный тип узла {node.kind!r}; допустимо: {list(NODE_KINDS)}",
                )
            )

    # -- dangling edges ---------------------------------------------------
    for edge in graph.edges:
        if edge.from_node not in by_id:
            errors.append(
                NodeIssue(
                    edge.from_node,
                    "edge_unknown_source",
                    f"Ребро из несуществующего узла {edge.from_node!r}",
                )
            )
        if edge.to_node not in by_id:
            errors.append(
                NodeIssue(
                    edge.to_node,
                    "edge_unknown_target",
                    f"Ребро в несуществующий узел {edge.to_node!r}",
                )
            )

    # -- required path nodes ---------------------------------------------
    for kind in OBSERVATION_PATH:
        nodes_of_kind = graph.by_kind(kind)
        if not nodes_of_kind:
            errors.append(
                NodeIssue(kind.lower(), "missing_path_node", f"В графе нет узла типа {kind}")
            )
        elif len(nodes_of_kind) > 1:
            for node in nodes_of_kind[1:]:
                errors.append(
                    NodeIssue(
                        node.node_id,
                        "duplicate_path_node",
                        f"Допустим только один узел типа {kind}",
                    )
                )

    # -- cycles -----------------------------------------------------------
    order, cycle_issues = _topological_order(graph)
    errors.extend(cycle_issues)

    # -- warmup -----------------------------------------------------------
    for node in graph.nodes:
        if node.kind in {"Indicators", "Label"} and node.warmup is None:
            errors.append(
                NodeIssue(
                    node.node_id,
                    "missing_warmup",
                    "Узел окна обязан объявлять warmup, иначе модель увидит недогретые значения",
                )
            )
        elif node.warmup is not None and node.warmup < 0:
            errors.append(NodeIssue(node.node_id, "negative_warmup", "warmup не может быть отрицательным"))

    # -- unit/shape mismatches per edge ----------------------------------
    for edge in graph.edges:
        source = by_id.get(edge.from_node)
        target = by_id.get(edge.to_node)
        if source is None or target is None:
            continue
        expected = ACCEPTS.get(target.kind)
        if expected is None:
            continue
        if expected == "":
            errors.append(
                NodeIssue(
                    edge.to_node,
                    "unit_mismatch",
                    f"Узел {target.kind} не принимает входные данные "
                    f"(получено {source.units or 'unknown'} от {source.node_id})",
                )
            )
            continue
        if not source.units:
            errors.append(
                NodeIssue(
                    source.node_id,
                    "missing_units",
                    f"Узел {source.node_id} не объявляет выходные единицы измерения",
                )
            )
            continue
        family_source = UNIT_FAMILIES.get(source.units, source.units)
        if family_source != expected:
            errors.append(
                NodeIssue(
                    edge.to_node,
                    "unit_mismatch",
                    f"Несовместимые единицы на ребре {source.node_id} -> {target.node_id}: "
                    f"{source.units} (семейство {family_source}) вместо {expected}",
                )
            )
        if edge.units and UNIT_FAMILIES.get(edge.units, edge.units) != family_source:
            warnings.append(
                NodeIssue(
                    edge.to_node,
                    "edge_unit_mismatch",
                    f"Ребро {source.node_id} -> {target.node_id} объявляет {edge.units}, "
                    f"а узел выдаёт {source.units}",
                    "warning",
                )
            )

    # -- label leaking into the observation path -------------------------
    incoming = _incoming(graph.edges)
    model_inputs = graph.by_kind("ModelInput")
    label_isolated = True
    if model_inputs:
        for node in graph.by_kind(LABEL_NODE):
            leaked = _reachable_from(node.node_id, _outgoing(graph.edges))
            hits = [mi.node_id for mi in model_inputs if mi.node_id in leaked]
            if hits:
                label_isolated = False
                errors.append(
                    NodeIssue(
                        node.node_id,
                        "label_leak",
                        f"Метка попадает во вход модели через {', '.join(sorted(hits))}: "
                        "label-ветка должна быть отдельной",
                    )
                )
        # Also catch a label node placed upstream of ModelInput indirectly.
        for model_input in model_inputs:
            for ancestor in _ancestors_of(model_input.node_id, incoming):
                ancestor_node = by_id.get(ancestor)
                if ancestor_node is not None and ancestor_node.kind == LABEL_NODE:
                    if not any(issue.node_id == ancestor for issue in errors):
                        label_isolated = False
                        errors.append(
                            NodeIssue(
                                ancestor,
                                "label_leak",
                                "Метка находится в предках входа модели",
                            )
                        )

    # -- warnings ---------------------------------------------------------
    if not graph.by_kind(LABEL_NODE):
        warnings.append(
            NodeIssue(
                "graph",
                "no_label_branch",
                "В графе нет label-ветки: обучение с учителем невозможно",
                "warning",
            )
        )
    for node in graph.nodes:
        if node.kind == "ModelInput" and not _ancestors_of(node.node_id, incoming):
            warnings.append(
                NodeIssue(node.node_id, "orphan_model_input", "Вход модели не связан с признаками", "warning")
            )
    normalizes = graph.by_kind("Normalize")
    for node in normalizes:
        if str(node.params.get("fit", "train_only")) != "train_only":
            warnings.append(
                NodeIssue(
                    node.node_id,
                    "scaler_not_train_only",
                    "Нормализация не помечена как train_only: возможна утечка в валидацию",
                    "warning",
                )
            )

    feature_ids = _graph_feature_ids(graph)
    warmup = max((node.warmup or 0) for node in graph.nodes) if graph.nodes else 0
    return ValidationResult(
        ok=not errors,
        errors=tuple(errors),
        warnings=tuple(warnings),
        order=order,
        warmup=warmup,
        feature_ids=feature_ids,
        graph_hash=graph_hash(graph),
        label_isolated=label_isolated,
    )


def _graph_feature_ids(graph: FeatureGraph) -> tuple[str, ...]:
    ids: list[str] = []
    for node in graph.by_kind("Indicators"):
        raw = node.params.get("features") or ()
        for item in raw:
            fid = str(item)
            if fid not in ids:
                ids.append(fid)
    return tuple(ids)


def assert_graph_ok(graph: FeatureGraph) -> ValidationResult:
    """Validate and raise a structured 422 when the graph is unusable."""
    result = validate_graph(graph)
    if not result.ok:
        raise ValidationError(
            "граф признаков не прошёл проверку",
            code="invalid_feature_graph",
            details={"errors": [issue.to_dict() for issue in result.errors]},
            field_errors=[
                {"field": issue.node_id, "message": issue.message, "code": issue.code}
                for issue in result.errors
            ],
        )
    return result


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _cache_key(graph: FeatureGraph, dataset_hash: str, *, horizon: int, cutoff: str) -> CacheKey:
    return CacheKey(
        dataset_hash=dataset_hash,
        level="feature",
        graph_hash=graph_hash(graph),
        impl_version=GRAPH_IMPL_VERSION,
        horizon=horizon,
        cutoff=cutoff,
        extra=(("kind", "observation"), ("preset", graph.preset)),
    )


def label_cache_key(graph: FeatureGraph, dataset_hash: str, *, horizon: int, cutoff: str) -> CacheKey:
    """Label artifacts use the ``kind: label`` namespace of the cache key."""
    return CacheKey(
        dataset_hash=dataset_hash,
        level="feature",
        graph_hash=graph_hash(graph),
        impl_version=GRAPH_IMPL_VERSION,
        horizon=horizon,
        cutoff=cutoff,
        extra=(("kind", "label"), ("preset", graph.preset)),
    )


def _label_params(graph: FeatureGraph) -> dict[str, Any]:
    nodes = graph.by_kind(LABEL_NODE)
    if not nodes:
        return {}
    return dict(nodes[0].params)


def _execute(graph: FeatureGraph, dataset_frame: pl.DataFrame) -> dict[str, Any]:
    """Topological execution returning a JSON-serialisable artifact."""
    result = validate_graph(graph)
    if not result.ok:
        assert_graph_ok(graph)  # raises with per-node detail
    feature_ids = list(result.feature_ids)
    if not feature_ids:
        raise ValidationError(
            "узел Indicators не содержит признаков",
            code="empty_indicator_node",
            field_errors=[{"field": "indicators", "message": "features is empty", "code": "required"}],
        )
    observations = F.compute_features(dataset_frame, feature_ids, trim=True)
    payload: dict[str, Any] = {
        "graph_hash": result.graph_hash,
        "preset": graph.preset,
        "feature_ids": feature_ids,
        "warmup": result.warmup,
        "columns": observations.columns,
        "rows": observations.height,
        "observations": _rows_to_json(observations.to_dicts()),
    }
    label_params = _label_params(graph)
    if label_params:
        horizon_bars = int(label_params.get("horizon_bars") or 1)
        labels = F.compute_labels(
            dataset_frame,
            horizon_bars=horizon_bars,
            label_kind=str(label_params.get("kind") or "forward_return"),
        )
        payload["labels"] = {
            "horizon_bars": horizon_bars,
            "rows": labels.height,
            "observations": _rows_to_json(labels.to_dicts()),
        }
    return payload


def _encode_value(value: Any) -> Any:
    """Exact, unambiguous JSON encoding for artifact payloads."""
    from datetime import date, datetime

    if isinstance(value, datetime):
        return {"__ts__": value.isoformat(timespec="microseconds")}
    if isinstance(value, date):
        return {"__d__": value.isoformat()}
    if isinstance(value, float):
        if value != value:  # NaN -> JSON null is lossy, so be explicit
            return {"__f__": "nan"}
        if value in (float("inf"), float("-inf")):
            return {"__f__": "inf" if value > 0 else "-inf"}
        return value
    return value


def _decode_value(value: Any) -> Any:
    from datetime import date, datetime

    if isinstance(value, dict):
        if "__ts__" in value:
            return datetime.fromisoformat(str(value["__ts__"]))
        if "__d__" in value:
            return date.fromisoformat(str(value["__d__"]))
        if "__f__" in value:
            return float(str(value["__f__"]).replace("nan", "nan"))
    return value


def _rows_to_json(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: _encode_value(value) for key, value in row.items()} for row in rows]


def _rows_from_json(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: _decode_value(value) for key, value in row.items()} for row in rows]


def compute_graph(
    dataset_frame: pl.DataFrame,
    graph: FeatureGraph,
    *,
    dataset_hash: str = "",
    horizon: int = 0,
    cutoff: str = "",
    use_cache: bool = True,
) -> pl.DataFrame:
    """Execute the graph topologically and return the observation frame.

    The result is cached under ``CacheKey(level="feature", graph_hash=...)``. A
    second identical call does not invoke the builder; changing the graph hash
    produces a cache miss, which is asserted by the test suite.
    """
    result = assert_graph_ok(graph)
    resolved_hash = dataset_hash or _frame_hash(dataset_frame)
    horizon_value = horizon or int(_label_params(graph).get("horizon_bars") or 0)
    key = _cache_key(graph, resolved_hash, horizon=horizon_value, cutoff=cutoff)
    if not use_cache:
        artifact = _execute(graph, dataset_frame)
        return _observations_frame(artifact)
    cache = get_artifact_cache()
    artifact, _hit = cache.get_or_build(
        key,
        lambda: _execute(graph, dataset_frame),
        dependencies=[resolved_hash],
    )
    _ = result
    return _observations_frame(artifact)


def _observations_frame(artifact: dict[str, Any]) -> pl.DataFrame:
    """Rebuild a typed, column-ordered frame from a cached artifact payload."""
    frame = pl.DataFrame(
        _rows_from_json(artifact["observations"]),
        schema_overrides={
            "ts": pl.Datetime(time_unit="us", time_zone="UTC"),
            "available_at": pl.Datetime(time_unit="us", time_zone="UTC"),
            "instrument_id": pl.Utf8,
        },
        infer_schema_length=None,
    )
    ordered = [column for column in (artifact.get("columns") or frame.columns) if column in frame.columns]
    if ordered:
        frame = frame.select([pl.col(name) for name in ordered])
    return frame.sort(["instrument_id", "ts"])


def compute_graph_labels(
    dataset_frame: pl.DataFrame,
    graph: FeatureGraph,
    *,
    dataset_hash: str = "",
    cutoff: str = "",
    use_cache: bool = True,
) -> pl.DataFrame:
    """Materialise the isolated label branch."""
    label_params = _label_params(graph)
    if not label_params:
        raise ValidationError(
            "в графе нет label-ветки",
            code="missing_label_branch",
            field_errors=[{"field": "graph", "message": "no Label node", "code": "missing"}],
        )
    resolved_hash = dataset_hash or _frame_hash(dataset_frame)
    key = label_cache_key(
        graph, resolved_hash, horizon=int(label_params.get("horizon_bars") or 1), cutoff=cutoff
    )
    builder = lambda: _build_labels(dataset_frame, label_params)  # noqa: E731 - tiny builder
    if not use_cache:
        artifact = builder()
    else:
        artifact, _hit = get_artifact_cache().get_or_build(
            key, builder, dependencies=[resolved_hash]
        )
    frame = pl.DataFrame(
        _rows_from_json(artifact["observations"]),
        schema_overrides={
            "ts": pl.Datetime(time_unit="us", time_zone="UTC"),
            "label_available_at": pl.Datetime(time_unit="us", time_zone="UTC"),
            "instrument_id": pl.Utf8,
        },
        infer_schema_length=None,
    )
    return frame.sort(["instrument_id", "ts"])


def _build_labels(dataset_frame: pl.DataFrame, label_params: dict[str, Any]) -> dict[str, Any]:
    labels = F.compute_labels(
        dataset_frame,
        horizon_bars=int(label_params.get("horizon_bars") or 1),
        label_kind=str(label_params.get("kind") or "forward_return"),
    )
    return {
        "kind": "label",
        "horizon_bars": int(label_params.get("horizon_bars") or 1),
        "rows": labels.height,
        "observations": _rows_to_json(labels.to_dicts()),
    }


def _frame_hash(frame: pl.DataFrame) -> str:
    """Content hash of a bar frame (stable under row order)."""
    if frame.height == 0:
        return "empty"
    subset = frame.select(
        [pl.col(name) for name in ("instrument_id", "ts", "close", "volume") if name in frame.columns]
    ).sort(["instrument_id", "ts"] if "instrument_id" in frame.columns else ["ts"])
    payload = json.dumps(subset.to_dicts(), sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:32]


def frame_hash(frame: pl.DataFrame) -> str:
    """Public alias used by the trainer and preflight."""
    return _frame_hash(frame)


__all__ = [
    "GRAPH_IMPL_VERSION",
    "GRAPH_PRESETS",
    "LABEL_NODE",
    "NODE_KINDS",
    "OBSERVATION_PATH",
    "FeatureGraph",
    "GraphEdge",
    "GraphNode",
    "NodeIssue",
    "ValidationResult",
    "assert_graph_ok",
    "compute_graph",
    "compute_graph_labels",
    "frame_hash",
    "graph_hash",
    "label_cache_key",
    "preset_graph",
    "validate_graph",
]
