"""The control profile plus four research presets, from the audit spec.

These are **starting hypotheses**, not validated strategies. Every number comes
from ``Traider_Pro_Agent_Kit/spec/research_presets.v1.json`` and is kept here so
the API can explain a preset before it is run: hold limit, rebalance frequency,
per-position cap, gross cap, risk per trade, daily and drawdown stops, turnover
budget and the edge buffer over costs.

The presets deliberately cannot enable leverage, shorting, or automatic approval;
those switches exist in the spec as ``false`` and are not exposed as options.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

PRESET_SPEC_VERSION = 1

#: Shared execution assumptions of the research programme (spec §6).
EXECUTION_DEFAULTS: dict[str, Any] = {
    "max_participation": 0.02,
    "min_latency_bars": 1,
    "price_model": "reference_price_with_separate_slippage_debit",
    "ambiguous_stop_take": "stop_first",
    "hold_overnight": False,
    "allow_leverage": False,
    "allow_short": False,
    "allow_live": False,
    "auto_approve": False,
}


@dataclass(frozen=True, slots=True)
class ResearchPreset:
    """One pre-declared research hypothesis with hard risk limits."""

    preset_id: str
    label: str
    aggressive: bool
    family: str
    models: tuple[str, ...]
    principle: str
    bar_min: int
    horizon_bars: int
    rebalance_bars: int
    max_positions: int
    position_cap: float
    gross_cap: float
    risk_per_trade: float
    daily_loss_trigger: float
    drawdown_trigger: float
    turnover_daily_cap: float
    edge_buffer_bps: int
    stop_atr: float
    take_atr: float
    min_weight_change: float
    signal: str
    signal_params: dict[str, Any] = field(default_factory=dict)

    @property
    def hold_minutes(self) -> int:
        return int(self.bar_min * self.horizon_bars)

    @property
    def rebalance_minutes(self) -> int:
        return int(self.bar_min * self.rebalance_bars)

    def to_dict(self) -> dict[str, Any]:
        return preset_payload(self)


def preset_payload(preset: ResearchPreset) -> dict[str, Any]:
    """The preset as the API and the UI need it, with derived numbers."""
    return {
        "preset_id": preset.preset_id,
        "spec_version": PRESET_SPEC_VERSION,
        "label": preset.label,
        "aggressive": bool(preset.aggressive),
        "family": preset.family,
        "models": list(preset.models),
        "signal": preset.signal,
        "signal_params": dict(preset.signal_params),
        "bar_min": int(preset.bar_min),
        "horizon_bars": int(preset.horizon_bars),
        "hold_minutes": preset.hold_minutes,
        "rebalance_bars": int(preset.rebalance_bars),
        "rebalance_minutes": preset.rebalance_minutes,
        "max_positions": int(preset.max_positions),
        "position_cap": float(preset.position_cap),
        "gross_cap": float(preset.gross_cap),
        "risk_per_trade": float(preset.risk_per_trade),
        "daily_loss_trigger": float(preset.daily_loss_trigger),
        "drawdown_trigger": float(preset.drawdown_trigger),
        "turnover_daily_cap": float(preset.turnover_daily_cap),
        "edge_buffer_bps": int(preset.edge_buffer_bps),
        "stop_atr": float(preset.stop_atr),
        "take_atr": float(preset.take_atr),
        "min_weight_change": float(preset.min_weight_change),
        "execution": dict(EXECUTION_DEFAULTS),
    }


PRESETS: tuple[ResearchPreset, ...] = (
    ResearchPreset(
        preset_id="control",
        label="Контроль",
        aggressive=False,
        family="ranking",
        models=("Ridge",),
        principle=(
            "Ridge на относительной доходности и волатильности; сравнение со "
            "свободными деньгами, равными долями и простым моментумом"
        ),
        bar_min=15,
        horizon_bars=8,
        rebalance_bars=4,
        max_positions=8,
        position_cap=0.12,
        gross_cap=0.70,
        risk_per_trade=0.0025,
        daily_loss_trigger=0.01,
        drawdown_trigger=0.08,
        turnover_daily_cap=1.0,
        edge_buffer_bps=5,
        stop_atr=1.5,
        take_atr=3.0,
        min_weight_change=0.02,
        signal="relative_strength",
    ),
    ResearchPreset(
        preset_id="breakout_5",
        label="Пробой с объёмом",
        aggressive=True,
        family="ranking",
        models=("LightGBM", "CatBoost"),
        principle=(
            "Закрытие выше максимума 20 прошлых баров минимум на 0,1 ATR, объём "
            "не ниже 1,8 медианы сопоставимого времени прошлых сессий"
        ),
        bar_min=5,
        horizon_bars=6,
        rebalance_bars=2,
        max_positions=4,
        position_cap=0.25,
        gross_cap=0.90,
        risk_per_trade=0.006,
        daily_loss_trigger=0.02,
        drawdown_trigger=0.12,
        turnover_daily_cap=2.5,
        edge_buffer_bps=10,
        stop_atr=1.5,
        take_atr=3.0,
        min_weight_change=0.03,
        signal="breakout",
        signal_params={
            "previous_high_bars": 20,
            "min_relative_volume": 1.8,
            "min_atr_breakout": 0.1,
        },
    ),
    ResearchPreset(
        preset_id="momentum_15",
        label="Импульс лидеров",
        aggressive=True,
        family="ranking",
        models=("CatBoost", "LightGBM"),
        principle=(
            "Положительная относительная доходность за 4 и 12 баров, цена выше "
            "EMA(20); удержание позиции до седьмого места при соблюдении рисков"
        ),
        bar_min=15,
        horizon_bars=8,
        rebalance_bars=2,
        max_positions=5,
        position_cap=0.22,
        gross_cap=0.95,
        risk_per_trade=0.0075,
        daily_loss_trigger=0.025,
        drawdown_trigger=0.15,
        turnover_daily_cap=2.0,
        edge_buffer_bps=8,
        stop_atr=2.0,
        take_atr=4.0,
        min_weight_change=0.03,
        signal="momentum",
        signal_params={"relative_return_bars": [4, 12], "ema_bars": 20, "keep_through_rank": 7},
    ),
    ResearchPreset(
        preset_id="vwap_5",
        label="Возврат к VWAP",
        aggressive=True,
        family="regression",
        models=("Ridge", "CatBoost"),
        principle=(
            "Отклонение от сессионной VWAP нормируется по 20 прошлым барам; вход "
            "после возврата к нулю, выход у VWAP, по стопу 1,2 ATR или через 3 бара"
        ),
        bar_min=5,
        horizon_bars=3,
        rebalance_bars=1,
        max_positions=4,
        position_cap=0.20,
        gross_cap=0.75,
        risk_per_trade=0.005,
        daily_loss_trigger=0.015,
        drawdown_trigger=0.10,
        turnover_daily_cap=2.0,
        edge_buffer_bps=12,
        stop_atr=1.2,
        take_atr=2.0,
        min_weight_change=0.03,
        signal="vwap_reversion",
        signal_params={
            "z_window_bars": 20,
            "entry_z_max": -2.0,
            "require_recovery": True,
            "exit_at_vwap": True,
        },
    ),
    ResearchPreset(
        preset_id="rotation_30",
        label="Ротация по тренду",
        aggressive=True,
        family="portfolio",
        models=("PPO", "SAC", "TD3"),
        principle=(
            "EMA(8) выше EMA(24) и доля растущих бумаг не ниже 55%; вне режима "
            "новые входы не открываются"
        ),
        bar_min=30,
        horizon_bars=12,
        rebalance_bars=2,
        max_positions=4,
        position_cap=0.30,
        gross_cap=0.95,
        risk_per_trade=0.0075,
        daily_loss_trigger=0.025,
        drawdown_trigger=0.15,
        turnover_daily_cap=1.5,
        edge_buffer_bps=10,
        stop_atr=2.0,
        take_atr=4.0,
        min_weight_change=0.04,
        signal="trend_rotation",
        signal_params={
            "ema_fast": 8,
            "ema_slow": 24,
            "min_positive_breadth": 0.55,
            "fallback": "cash",
        },
    ),
)


def build_presets() -> tuple[ResearchPreset, ...]:
    """All research presets in declaration order (control first)."""
    return PRESETS


def get_preset(preset_id: str) -> ResearchPreset | None:
    for preset in PRESETS:
        if preset.preset_id == preset_id:
            return preset
    return None


def risk_limits_of(preset: ResearchPreset) -> dict[str, float]:
    """Limits the trainer accepts, derived from the preset (server-authoritative)."""
    return {
        "max_position_weight": float(preset.position_cap),
        "max_gross_exposure": float(preset.gross_cap),
        "max_positions": int(preset.max_positions),
        "stop_loss_pct": 0.0,
        "take_profit_pct": 0.0,
    }


__all__ = [
    "EXECUTION_DEFAULTS",
    "PRESETS",
    "PRESET_SPEC_VERSION",
    "ResearchPreset",
    "build_presets",
    "get_preset",
    "preset_payload",
    "risk_limits_of",
]
