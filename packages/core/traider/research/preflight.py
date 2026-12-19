"""Training preflight: everything the wizard must know before queuing a job.

The response is deliberately split so the client can bind "Run" to a config
fingerprint:

* ``errors`` — blocking problems (unknown algorithm, unusable dataset, missing
  dependency, planned algorithm, too few bars for the requested folds);
* ``warnings`` — degradations the user may accept (small universe, heavy cache
  estimate, no label branch);
* ``cache_estimate`` — artifacts that will be built and their approximate size;
* ``effective_config`` — the fully resolved configuration that the job will use;
* ``config_hash`` — hash of ``effective_config``; the client resets ``ready`` when
  the user changes any input and must bind its "ready" flag to this hash;
* ``ready`` — ``errors`` is empty.

The module is pure computation over already-resolved catalog rows so it can be
unit-tested without HTTP.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable

from ..errors import ValidationError
from ..research import features as F
from ..research import graph as G
from ..research.gbdt import dependency_report
from ..research.registry import ALGORITHM_CATALOG, get_algorithm
from .splits import make_folds
from ..causality import PurgeRule

PREFLIGHT_IMPL_VERSION = "3"

MIN_BARS_PER_INSTRUMENT = 120
DEFAULT_INTERVAL_MIN = 5


@dataclass(frozen=True, slots=True)
class Issue:
    code: str
    message: str
    field: str = ""
    hint: str = ""
    severity: str = "error"

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "field": self.field,
            "hint": self.hint,
            "severity": self.severity,
        }


@dataclass(slots=True)
class PreflightResult:
    ready: bool = False
    errors: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)
    cache_estimate: dict[str, Any] = field(default_factory=dict)
    effective_config: dict[str, Any] = field(default_factory=dict)
    config_hash: str = ""
    dependencies: dict[str, bool] = field(default_factory=dict)
    graph_validation: dict[str, Any] = field(default_factory=dict)
    checks: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "errors": [issue.to_dict() for issue in self.errors],
            "warnings": [issue.to_dict() for issue in self.warnings],
            "cache_estimate": dict(self.cache_estimate),
            "effective_config": dict(self.effective_config),
            "config_hash": self.config_hash,
            "dependencies": dict(self.dependencies),
            "graph_validation": dict(self.graph_validation),
            "checks": list(self.checks),
        }


@dataclass(slots=True)
class DatasetFacts:
    """What preflight needs to know about a dataset, already measured."""

    manifest_id: str
    dataset_hash: str = ""
    instrument_count: int = 0
    bar_count: int = 0
    min_bars_per_instrument: int = 0
    coverage_ratio: float = 0.0
    first_ts: str | None = None
    last_ts: str | None = None
    interval_min: int = DEFAULT_INTERVAL_MIN
    quality_ok: bool = True
    quality_notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_id": self.manifest_id,
            "dataset_hash": self.dataset_hash,
            "instrument_count": int(self.instrument_count),
            "bar_count": int(self.bar_count),
            "min_bars_per_instrument": int(self.min_bars_per_instrument),
            "coverage_ratio": round(float(self.coverage_ratio), 4),
            "first_ts": self.first_ts,
            "last_ts": self.last_ts,
            "interval_min": int(self.interval_min),
            "quality_ok": bool(self.quality_ok),
        }


def hash_config(config: dict[str, Any]) -> str:
    """Stable hash binding the client's "ready" flag to one configuration."""
    material = json.dumps(config, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def _validate_params(
    algorithm_id: str,
    params: dict[str, Any] | None,
    *,
    errors: list[Issue],
) -> dict[str, Any]:
    """Resolve model parameters against the catalog schema.

    The schema is the contract: an unknown key is a typo the server must reject
    (otherwise it silently does nothing), and a value outside the declared range
    is a configuration mistake. Defaults are filled in so the effective config
    shows exactly what will be trained.
    """
    spec = get_algorithm(algorithm_id)
    if spec is None:
        return {}
    provided = dict(params or {})
    known = {item.name: item for item in spec.param_schema}
    unknown = sorted(set(provided) - set(known))
    if unknown:
        errors.append(
            Issue(
                code="unknown_param",
                message=f"{algorithm_id}: неизвестные параметры {', '.join(unknown)}",
                field="params",
                hint="Допустимо: " + ", ".join(sorted(known)) if known else "Параметров нет",
            )
        )
    resolved: dict[str, Any] = {}
    for name, item in known.items():
        value = provided.get(name, item.default)
        if item.kind == "int":
            try:
                number = int(value)
            except (TypeError, ValueError):
                errors.append(
                    Issue(
                        code="invalid_param",
                        message=f"{algorithm_id}.{name}: ожидается целое число",
                        field=f"params.{name}",
                    )
                )
                continue
            if item.minimum is not None and number < item.minimum:
                errors.append(
                    Issue(
                        code="param_out_of_range",
                        message=f"{algorithm_id}.{name}: не меньше {item.minimum}",
                        field=f"params.{name}",
                    )
                )
                continue
            if item.maximum is not None and number > item.maximum:
                errors.append(
                    Issue(
                        code="param_out_of_range",
                        message=f"{algorithm_id}.{name}: не больше {item.maximum}",
                        field=f"params.{name}",
                    )
                )
                continue
            resolved[name] = number
        elif item.kind == "float":
            try:
                number = float(value)
            except (TypeError, ValueError):
                errors.append(
                    Issue(
                        code="invalid_param",
                        message=f"{algorithm_id}.{name}: ожидается число",
                        field=f"params.{name}",
                    )
                )
                continue
            if (item.minimum is not None and number < item.minimum) or (
                item.maximum is not None and number > item.maximum
            ):
                errors.append(
                    Issue(
                        code="param_out_of_range",
                        message=f"{algorithm_id}.{name}: допустимо {item.minimum}..{item.maximum}",
                        field=f"params.{name}",
                    )
                )
                continue
            resolved[name] = number
        elif item.kind == "bool":
            resolved[name] = bool(value)
        elif item.kind == "enum":
            text = str(value)
            if item.options and text not in item.options:
                errors.append(
                    Issue(
                        code="invalid_param",
                        message=f"{algorithm_id}.{name}: допустимо {', '.join(item.options)}",
                        field=f"params.{name}",
                    )
                )
                continue
            resolved[name] = text
        else:
            resolved[name] = value
    return resolved


def _cache_estimate(
    dataset: DatasetFacts,
    *,
    feature_count: int,
    folds: int,
    interval_min: int,
    algorithms: int,
) -> dict[str, Any]:
    rows = max(0, int(dataset.bar_count))
    per_row_bytes = 8 * max(1, feature_count + 3) + 48
    feature_bytes = rows * max(0, feature_count) * 8
    label_bytes = rows * 16
    scaler_bytes = folds * max(1, feature_count) * 32
    tensor_bytes = int(feature_bytes * 1.0)
    total = feature_bytes + label_bytes + scaler_bytes + tensor_bytes
    return {
        "rows": rows,
        "features": int(feature_count),
        "folds": int(folds),
        "algorithms": int(algorithms),
        "estimated_bytes": int(total),
        "estimated_megabytes": round(total / (1024 * 1024), 2),
        "by_level": {
            "feature": int(feature_bytes),
            "labels": int(label_bytes),
            "scaler": int(scaler_bytes),
            "tensor": int(tensor_bytes),
        },
        "row_bytes_estimate": int(per_row_bytes),
        "interval_min": int(interval_min),
        "note": (
            "Оценка по числу строк и признаков; фактический размер пишется в "
            "реестр cache_artifacts после сборки"
        ),
    }


def run_preflight(
    *,
    dataset: DatasetFacts,
    algorithm_ids: Iterable[str],
    feature_selection: str = "auto",
    preset: str = "technical",
    n_folds: int = 4,
    horizon_bars: int = 3,
    embargo_bars: int = 1,
    risk_profile: str = "default",
    profile: dict[str, Any] | None = None,
    capital: str = "1000000",
    commission_bps: float = 5.0,
    slippage_bps: float = 2.0,
    test_fraction: float = 0.2,
    feature_ids: Iterable[str] | None = None,
    graph_payload: dict[str, Any] | None = None,
    known_risk_profiles: Iterable[str] = ("conservative", "default", "aggressive"),
    params: dict[str, Any] | None = None,
    fee_profile: Any = None,
) -> PreflightResult:
    """Resolve and validate a training request without touching heavy work."""
    errors: list[Issue] = []
    warnings: list[Issue] = []
    checks: list[dict[str, Any]] = []
    algorithms = list(dict.fromkeys(str(item) for item in algorithm_ids))
    deps = dependency_report()
    resolved_params = _validate_params(
        algorithms[0] if algorithms else "", params, errors=errors
    )

    if not algorithms:
        errors.append(
            Issue(
                code="no_algorithm",
                message="Не выбран ни один алгоритм",
                field="algorithm",
                hint="Выберите Ridge как baseline или GBDT/PPO",
            )
        )

    # -- algorithm availability ------------------------------------------
    for algorithm_id in algorithms:
        from .registry import RETIRED_ALGORITHMS
        if algorithm_id in RETIRED_ALGORITHMS:
            errors.append(Issue(code="algorithm_retired",message=f"{algorithm_id}: {RETIRED_ALGORITHMS[algorithm_id]}",field="algorithm"))
            continue
        spec = get_algorithm(algorithm_id)
        if spec is None:
            errors.append(
                Issue(
                    code="unknown_algorithm",
                    message=f"Алгоритм {algorithm_id!r} отсутствует в реестре",
                    field="algorithm",
                    hint="Доступные: " + ", ".join(entry.algorithm_id for entry in ALGORITHM_CATALOG),
                )
            )
            continue
        if spec.status != "available":
            errors.append(
                Issue(
                    code="algorithm_not_implemented",
                    message=f"{algorithm_id}: {spec.reason}",
                    field="algorithm",
                    hint="Выберите реализованный алгоритм; заглушка не будет запущена",
                )
            )
            continue
        missing = [module for module in spec.requires if not deps.get(module, False)]
        if missing:
            errors.append(
                Issue(
                    code="dependency_missing",
                    message=f"{algorithm_id}: не установлены пакеты {', '.join(missing)}",
                    field="algorithm",
                    hint=f"pip install '{' '.join(missing)}'",
                )
            )
        checks.append(
            {
                "name": f"algorithm:{algorithm_id}",
                "ok": not missing and spec.status == "available",
                "detail": spec.reason,
            }
        )

    # -- dataset ---------------------------------------------------------
    if not dataset.manifest_id:
        errors.append(
            Issue(
                code="no_dataset",
                message="Не выбран набор данных",
                field="dataset",
                hint="Сначала подготовьте историю: POST /api/v1/data/sync",
            )
        )
    if dataset.instrument_count <= 0:
        errors.append(
            Issue(
                code="empty_universe",
                message="В наборе нет инструментов",
                field="dataset",
                hint="Запустите синхронизацию и проверьте покрытие",
            )
        )
    elif dataset.instrument_count < 3 and "portfolio" in preset:
        warnings.append(
            Issue(
                code="small_universe",
                message="Кросс-секционные признаки на менее чем 3 инструментах малоинформативны",
                field="dataset",
                severity="warning",
            )
        )
    if dataset.min_bars_per_instrument < MIN_BARS_PER_INSTRUMENT:
        errors.append(
            Issue(
                code="insufficient_history",
                message=(
                    f"Минимум по инструментам {dataset.min_bars_per_instrument} бар(ов), "
                    f"нужно не меньше {MIN_BARS_PER_INSTRUMENT}"
                ),
                field="dataset",
                hint="Увеличьте период или уменьшите число фолдов",
            )
        )
    if not dataset.quality_ok:
        for note in dataset.quality_notes:
            warnings.append(
                Issue(code="data_quality", message=note, field="dataset", severity="warning")
            )
    if dataset.coverage_ratio and dataset.coverage_ratio < 0.8:
        warnings.append(
            Issue(
                code="low_coverage",
                message=f"Покрытие данных {dataset.coverage_ratio:.0%}: часть баров отсутствует",
                field="dataset",
                severity="warning",
            )
        )
    checks.append(
        {
            "name": "dataset",
            "ok": bool(dataset.manifest_id) and dataset.instrument_count > 0,
            "detail": f"{dataset.instrument_count} инструментов, {dataset.bar_count} баров",
        }
    )

    # -- features --------------------------------------------------------
    if feature_ids is not None:
        selected = list(feature_ids)
        unknown = [fid for fid in selected if fid not in F.FEATURE_SPECS]
        if unknown:
            errors.append(
                Issue(
                    code="unknown_feature",
                    message=f"Неизвестные признаки: {', '.join(sorted(unknown))}",
                    field="features",
                    hint="Список: GET /api/v1/catalog/features",
                )
            )
            selected = [fid for fid in selected if fid in F.FEATURE_SPECS]
    elif preset in F.PRESETS:
        selected = list(F.preset_features(preset))
    else:
        errors.append(
            Issue(
                code="unknown_feature_preset",
                message=f"Неизвестный пресет признаков {preset!r}",
                field="features",
                hint="Доступно: " + ", ".join(F.PRESETS),
            )
        )
        selected = []
    if not selected:
        errors.append(
            Issue(
                code="no_features",
                message="Не выбрано ни одного признака",
                field="features",
                hint="Выберите пресет или отдельные признаки",
            )
        )
    warmup = F.warmup_of(selected) if selected else 0

    # -- graph -----------------------------------------------------------
    graph_validation: dict[str, Any] = {}
    try:
        graph = G.FeatureGraph.from_dict(graph_payload) if graph_payload else G.preset_graph(
            preset if preset in F.PRESETS else "basic"
        )
        validation = G.validate_graph(graph)
        graph_validation = validation.to_dict()
        for issue in validation.errors:
            errors.append(
                Issue(
                    code=issue.code,
                    message=issue.message,
                    field=f"graph.{issue.node_id}",
                    hint="Исправьте граф в инспекторе",
                )
            )
        for issue in validation.warnings:
            warnings.append(
                Issue(
                    code=issue.code,
                    message=issue.message,
                    field=f"graph.{issue.node_id}",
                    severity="warning",
                )
            )
        checks.append(
            {
                "name": "feature_graph",
                "ok": validation.ok,
                "detail": f"{len(validation.errors)} ошибок, {len(validation.warnings)} предупреждений",
            }
        )
    except ValidationError as exc:
        errors.append(
            Issue(code=exc.code, message=exc.message, field="graph", hint="Проверьте структуру графа")
        )

    # -- folds -----------------------------------------------------------
    interval_min = max(1, int(dataset.interval_min or DEFAULT_INTERVAL_MIN))
    purge = PurgeRule.from_minutes(
        max(1, horizon_bars * interval_min),
        embargo_minutes=max(0, embargo_bars * interval_min),
    )
    if dataset.min_bars_per_instrument > 0:
        try:
            fold_set = make_folds(
                dataset.min_bars_per_instrument,
                n_folds=max(1, n_folds),
                purge=purge,
                test_fraction=test_fraction,
            )
            checks.append(
                {
                    "name": "folds",
                    "ok": True,
                    "detail": f"{len(fold_set.folds)} фолдов, purge "
                    f"{purge.horizon.total_seconds() / 60:.0f} мин",
                }
            )
            min_train = min(fold.n_train for fold in fold_set.folds)
            if min_train < 30:
                warnings.append(
                    Issue(
                        code="small_train_fold",
                        message=f"В одном из фолдов всего {min_train} обучающих примеров",
                        field="folds",
                        severity="warning",
                    )
                )
        except ValidationError as exc:
            errors.append(
                Issue(
                    code=exc.code,
                    message=exc.message,
                    field="folds",
                    hint="Уменьшите число фолдов или увеличьте историю",
                )
            )
            checks.append({"name": "folds", "ok": False, "detail": exc.message})
    else:
        checks.append({"name": "folds", "ok": False, "detail": "нет данных для фолдов"})

    # -- risk profile ----------------------------------------------------
    allowed_profiles = set(known_risk_profiles)
    if allowed_profiles and risk_profile not in allowed_profiles:
        errors.append(
            Issue(
                code="unknown_risk_profile",
                message=f"Неизвестный риск-профиль {risk_profile!r}",
                field="risk_profile",
                hint="Доступно: " + ", ".join(sorted(allowed_profiles)),
            )
        )
    try:
        from decimal import Decimal, InvalidOperation

        capital_value = Decimal(str(capital))
        if not capital_value.is_finite() or capital_value <= 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        errors.append(
            Issue(
                code="invalid_capital",
                message="Капитал должен быть положительным десятичным числом",
                field="capital",
                hint="Например: 1000000",
            )
        )
        capital_value = None
    if commission_bps < 0 or slippage_bps < 0:
        errors.append(
            Issue(
                code="invalid_costs",
                message="Комиссия и проскальзывание не могут быть отрицательными",
                field="costs",
            )
        )
    if feature_selection not in {"auto", "manual", "preset"}:
        warnings.append(
            Issue(
                code="unknown_feature_selection",
                message=f"Неизвестный режим выбора признаков {feature_selection!r}: принят auto",
                field="features",
                severity="warning",
            )
        )

    features_meta = [F.FEATURE_SPECS[fid].to_dict() for fid in selected if fid in F.FEATURE_SPECS]
    effective_config: dict[str, Any] = {
        "impl_version": PREFLIGHT_IMPL_VERSION,
        "dataset": dataset.to_dict(),
        "algorithms": algorithms,
        "features": {
            "selection": feature_selection,
            "preset": preset,
            "feature_ids": selected,
            "warmup_bars": warmup,
            "count": len(selected),
        },
        "folds": {
            "n_folds": int(n_folds),
            "horizon_bars": int(horizon_bars),
            "embargo_bars": int(embargo_bars),
            "purge_minutes": purge.horizon.total_seconds() / 60.0,
            "embargo_minutes": purge.embargo.total_seconds() / 60.0,
            "test_fraction": float(test_fraction),
            "chronological": True,
        },
        "execution": {
            "commission_bps": float(commission_bps),
            "slippage_bps": float(slippage_bps),
            "execution_model": "next_available_quote",
            "stop_tie_break": "stop_first",
        },
        "fee_profile": (
            fee_profile.to_dict()
            if fee_profile is not None
            else {
                "buy_bps": format(Decimal(str(commission_bps)), "f"),
                "sell_bps": format(Decimal(str(commission_bps)), "f"),
                "slippage_buy_bps": format(Decimal(str(slippage_bps)), "f"),
                "slippage_sell_bps": format(Decimal(str(slippage_bps)), "f"),
                "status": "assumption",
                "note": "ставки заданы одной симметричной величиной",
            }
        ),
        "risk": {
            "profile": risk_profile,
            "limits": dict(profile or {}),
            "capital": format(capital_value, "f") if capital_value is not None else None,
        },
        "model_params": resolved_params,
        "seed": 42,
    }
    config_hash = hash_config(effective_config)
    cache_estimate = _cache_estimate(
        dataset,
        feature_count=len(selected),
        folds=int(n_folds),
        interval_min=interval_min,
        algorithms=len(algorithms),
    )
    result = PreflightResult(
        ready=not errors,
        errors=errors,
        warnings=warnings,
        cache_estimate=cache_estimate,
        effective_config={**effective_config, "features_detail": features_meta},
        config_hash=config_hash,
        dependencies=deps,
        graph_validation=graph_validation,
        checks=checks,
    )
    return result


__all__ = [
    "DEFAULT_INTERVAL_MIN",
    "MIN_BARS_PER_INSTRUMENT",
    "PREFLIGHT_IMPL_VERSION",
    "DatasetFacts",
    "Issue",
    "PreflightResult",
    "hash_config",
    "run_preflight",
]
