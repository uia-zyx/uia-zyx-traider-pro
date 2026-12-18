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

from dataclasses import dataclass, field, replace
from typing import Any, Mapping

PRESET_SPEC_VERSION = 2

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
    ResearchPreset(
        preset_id="autonomous",
        label="Автономная спекуляция",
        aggressive=True,
        family="portfolio",
        models=("PPO", "SAC", "TD3"),
        principle="Модель сама выбирает акции, удержание, выход и резерв. Допустима концентрация в одной бумаге.",
        bar_min=5,
        horizon_bars=72,
        rebalance_bars=1,
        max_positions=8,
        position_cap=1.0,
        gross_cap=1.0,
        risk_per_trade=0.01,
        daily_loss_trigger=0.05,
        drawdown_trigger=0.25,
        turnover_daily_cap=4.0,
        edge_buffer_bps=0,
        stop_atr=2.0,
        take_atr=4.0,
        min_weight_change=0.0,
        signal="policy",
    ),
)

# All three use the same execution engine with different holding horizons and
# concentration limits. They remain research profiles until validated.
_autonomous = PRESETS[-1]
PRESETS = (*PRESETS,
    replace(_autonomous, preset_id="scalp_policy", label="Скальпинг", horizon_bars=6,
            max_positions=3, position_cap=0.5,
            principle="Краткосрочное удержание до 30 минут торговых баров. Выбор входа и размера — политика."),
    replace(_autonomous, preset_id="intraday_policy", label="Внутридневная торговля",
            bar_min=15, horizon_bars=12, max_positions=5, position_cap=0.5,
            principle="Удержание до трёх часов торговых баров. Управление портфелем и деньгами."),
    replace(_autonomous, preset_id="focus_policy", label="Агрессивная концентрация",
            horizon_bars=12, max_positions=1,
            principle="До одной акции и до 100% капитала. Удержание до часа учебных баров."),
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


def resolve_run_limits(
    preset_id: str | None, payload: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """One research switch shared by validation, rankers and policies."""
    limits = _preset_limits(preset_id, payload)
    if (payload or {}).get("active_research") is True:
        request = payload or {}
        # An automatic ranking model forecasts several bars, unlike a policy
        # that chooses whether to hold on every bar. Respect a server-resolved
        # cadence when there is no named preset; old active presets retain
        # their previous per-bar behavior.
        cadence = max(1, int(request.get("rebalance_bars") or 1)) if not preset_id else 1
        band = max(0.0, float(request.get("min_weight_band") or 0)) if not preset_id else 0.0
        limits.update(active_research=True, rebalance_bars=cadence, min_weight_band=band,
                      turnover_daily_cap=0.0)
        limits["notes"].append(
            f"Активное исследование. Пересмотр через {cadence} бар(ов), полоса {band:.1%}. "
            "Лимиты риска и расходы сохранены."
        )
    return limits


def _preset_limits(
    preset_id: str | None, payload: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Resolve a job request against its research preset, server-side.

    A preset is not a hint in the form: it is the hypothesis the run claims to
    test. Before this, ``research_preset`` reached the preflight and stopped
    there — the trainer ran with whatever ``top_k``, ``horizon_bars`` and
    ``rebalance_bars`` the browser sent, so a run labelled "Контроль" could hold
    twice the positions its own principle allows (audit §5, prompt v2 §5).

    Resolution rules:
    * limits come from the preset and an explicit value may only **narrow** them;
    * cadence (horizon, rebalance, band, turnover cap) comes from the preset when
      the request does not state it, and a stated value is clamped to the preset;
    * ``top_k`` is clamped to ``max_positions``;
    * an unknown preset id raises so a job cannot silently run unconstrained.

    Returns a flat dict of fields to merge into the trainer config, plus
    ``applied`` (the preset id) and ``notes`` (what was clamped, in Russian).
    """
    if not preset_id:
        return {"applied": None, "notes": []}
    preset = get_preset(preset_id)
    if preset is None:
        raise KeyError(preset_id)
    request = dict(payload or {})
    notes: list[str] = []

    def _explicit(key: str) -> float | None:
        raw = request.get(key)
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    horizon_limit = preset.horizon_bars
    if preset.preset_id in {"autonomous", "scalp_policy", "intraday_policy", "focus_policy"}:
        interval = max(1,int(request.get("interval_min") or preset.bar_min))
        horizon_limit = max(1,preset.hold_minutes//interval)
    horizon = _explicit("horizon_bars")
    if horizon is None:
        horizon = float(horizon_limit)
    elif int(horizon) > int(horizon_limit):
        notes.append(
            f"горизонт {int(horizon)} бар(ов) сужен до {horizon_limit}: предел пресета"
        )
        horizon = float(horizon_limit)

    rebalance = _explicit("rebalance_bars")
    if rebalance is None:
        rebalance = float(preset.rebalance_bars)
    elif int(rebalance) < int(preset.rebalance_bars):
        notes.append(
            f"пересмотр каждые {int(rebalance)} бар(ов) растянут до "
            f"{preset.rebalance_bars}: пресет не чаще"
        )
        rebalance = float(preset.rebalance_bars)

    band = _explicit("min_weight_band")
    if band is None:
        band = float(preset.min_weight_change)
    elif band < float(preset.min_weight_change):
        band = float(preset.min_weight_change)

    turnover = _explicit("turnover_daily_cap")
    if turnover is None:
        turnover = float(preset.turnover_daily_cap)
    elif turnover > float(preset.turnover_daily_cap):
        notes.append(
            f"дневной оборот {turnover:g} ограничен {preset.turnover_daily_cap:g}: предел пресета"
        )
        turnover = float(preset.turnover_daily_cap)

    top_k = _explicit("top_k")
    resolved_top_k = int(preset.max_positions) if top_k is None else int(top_k)
    if resolved_top_k > int(preset.max_positions):
        notes.append(
            f"позиций {resolved_top_k} уменьшено до {preset.max_positions}: предел пресета"
        )
        resolved_top_k = int(preset.max_positions)

    explicit_limits = request.get("risk_limits")
    limits = risk_limits_of(preset)
    blocked: list[str] = []
    if isinstance(explicit_limits, dict):
        for key, ceiling in limits.items():
            if key not in explicit_limits:
                continue
            try:
                value = float(explicit_limits[key])
            except (TypeError, ValueError):
                blocked.append(f"{key}: ожидается число")
                continue
            if key == "max_positions":
                if int(value) > int(ceiling):
                    blocked.append(f"{key}: {int(value)} больше {int(ceiling)}")
                else:
                    limits[key] = int(value)
            elif abs(value) > abs(float(ceiling)) and float(ceiling) > 0:
                blocked.append(f"{key}: {value} превышает предел пресета {ceiling}")
            elif float(ceiling) > 0:
                limits[key] = value
    return {
        "applied": preset.preset_id,
        "horizon_bars": int(horizon),
        "rebalance_bars": int(rebalance),
        "min_weight_band": float(band),
        "turnover_daily_cap": float(turnover),
        "top_k": resolved_top_k,
        "risk_limits": limits,
        "position_band_minutes": preset.hold_minutes,
        "notes": notes,
        "blocked": blocked,
    }


__all__ = [
    "EXECUTION_DEFAULTS",
    "PRESETS",
    "PRESET_SPEC_VERSION",
    "ResearchPreset",
    "build_presets",
    "get_preset",
    "preset_payload",
    "resolve_run_limits",
    "risk_limits_of",
]
