"""Screener domain: causal factors, strategies, historical engine and scoring.

Importing the package registers the ``screener_run`` job handler (idempotent,
same key overwritten). It never imports :mod:`traider.routers`.
"""

from __future__ import annotations

from ..jobs import register_handler
from .engine import (
    DEFAULT_SCREENER_HORIZON_DAYS,
    SCREENER_HORIZONS,
    SCREENER_HORIZON_DAYS,
    SCREENER_PRESETS,
    TRADING_MINUTES_PER_DAY,
    ScreenerRequest,
    execute_screener,
    list_runs,
    load_run,
    run_screener,
)
from .factors import FACTOR_COLUMNS, FactorParams, assert_factors_causal, compute_factors
from .scoring import ScoringParams, ScoringWeights, rank_values, score_rows, select_weights
from .strategies import (
    STRATEGY_NAMES,
    StrategyParams,
    Trade,
    simulate_strategy,
    strategy_params_for_preset,
)

SCREENER_JOB_KINDS: tuple[str, ...] = ("screener_run",)


def _register_handlers() -> None:
    register_handler("screener_run", run_screener)


_register_handlers()

__all__ = [
    "DEFAULT_SCREENER_HORIZON_DAYS",
    "FACTOR_COLUMNS",
    "SCREENER_HORIZONS",
    "SCREENER_HORIZON_DAYS",
    "SCREENER_JOB_KINDS",
    "SCREENER_PRESETS",
    "TRADING_MINUTES_PER_DAY",
    "STRATEGY_NAMES",
    "FactorParams",
    "ScoringParams",
    "ScoringWeights",
    "ScreenerRequest",
    "StrategyParams",
    "Trade",
    "assert_factors_causal",
    "compute_factors",
    "execute_screener",
    "list_runs",
    "load_run",
    "rank_values",
    "run_screener",
    "score_rows",
    "select_weights",
    "simulate_strategy",
    "strategy_params_for_preset",
]
