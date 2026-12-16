"""Research layer: causal features, graphs, folds, models, trainer, replay.

The package is deliberately free of router imports: routers depend on
``research``, never the other way round. Heavy third-party libraries
(lightgbm, catboost, torch, stable_baselines3, optuna) are imported lazily inside
the functions that need them so the product starts and reports structured
errors when an optional extra is absent.

Invariants enforced here (see the acceptance list in the spec):

* every observation is causal — rolling windows look backward only, and labels
  live in their own cache namespace so they can never be joined by accident;
* folds are chronological, purged by the real label end time plus an embargo;
* scalers are fitted on train indices of one fold and their provenance is
  written to the artifact cache for later audit;
* models are compared on identical folds, costs and universe;
* nothing claims an exact resume unless the checkpoint truly round-trips.
"""

from __future__ import annotations

from .registry import (
    ALGORITHM_CATALOG,
    AlgorithmSpec,
    available_algorithms,
    dependency_available,
    get_algorithm,
)

RESEARCH_JOB_KINDS: tuple[str, ...] = (
    "train_experiment",
    "rl_train",
    "feature_warmup",
    "replay_session",
    "simulate",
)


def _register_handlers() -> None:
    """Register research job handlers (idempotent: the key is overwritten)."""
    from .replay import register as register_replay
    from .rl_trainer import register as register_rl
    from .simulate import register as register_simulate
    from .trainer import register as register_trainer
    from .warmup import register as register_warmup

    register_trainer()
    register_rl()
    register_warmup()
    register_replay()
    register_simulate()


_register_handlers()

__all__ = [
    "ALGORITHM_CATALOG",
    "RESEARCH_JOB_KINDS",
    "AlgorithmSpec",
    "available_algorithms",
    "dependency_available",
    "get_algorithm",
]
