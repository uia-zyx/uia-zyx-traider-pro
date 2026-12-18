"""Каталог моделей: всё, что реально работает, должно быть видно как доступное.

Регрессия, которую закрывает этот тест: шесть зарегистрированных моделей
(ElasticNet, Huber, Quantile, RandomForest, ExtraTrees, HistGradientBoosting)
объявляли ``requires=("sklearn",)``, а ``dependency_report()`` не содержал ключа
``sklearn``. ``report.get("sklearn", False)`` возвращал ``False``, каталог
помечал рабочих моделей как недоступные, и интерфейс показывал их серыми.

Модели были установлены и работали — ломалась только витрина.
"""

from __future__ import annotations

from traider.research.gbdt import dependency_report
from traider.research.registry import ALGORITHM_CATALOG


def test_dependency_report_mentions_every_required_module() -> None:
    """Любой модуль из ``requires`` обязан быть ключом отчёта.

    Иначе проверка доступности молча отвечает «нет» на установленный пакет.
    """
    report = dependency_report()
    required = {module for spec in ALGORITHM_CATALOG for module in spec.requires}
    missing = sorted(required - set(report))
    assert not missing, f"модули объявлены, но не проверяются: {missing}"


def test_sklearn_models_report_availability() -> None:
    """Модели на sklearn — не «недоступные» при установленном sklearn."""
    report = dependency_report()
    assert report["sklearn"] is True
    sklearn_models = [
        spec.algorithm_id
        for spec in ALGORITHM_CATALOG
        if "sklearn" in spec.requires
    ]
    assert len(sklearn_models) == 6, sklearn_models
    for algorithm_id in sklearn_models:
        spec = next(item for item in ALGORITHM_CATALOG if item.algorithm_id == algorithm_id)
        missing = [module for module in spec.requires if not report.get(module, False)]
        assert not missing, f"{algorithm_id}: ложно недоступен из-за {missing}"


def test_available_models_are_complete_list() -> None:
    """В каталоге есть все семейства: линейные, правила, леса, GBDT и RL."""
    families = {spec.family for spec in ALGORITHM_CATALOG if spec.status == "available"}
    for family in ("linear", "rule", "forest", "gbdt", "rl"):
        assert family in families, f"семейство {family} пропало из каталога"


def test_rl_algorithms_are_available() -> None:
    """PPO, SAC и TD3 зарегистрированы как доступные, а не «скоро»."""
    by_id = {spec.algorithm_id: spec for spec in ALGORITHM_CATALOG}
    for algorithm_id in ("PPO", "SAC", "TD3"):
        spec = by_id[algorithm_id]
        assert spec.status == "available"
        assert spec.task == "portfolio"
        report = dependency_report()
        missing = [module for module in spec.requires if not report.get(module, False)]
        assert not missing, f"{algorithm_id}: {missing}"
