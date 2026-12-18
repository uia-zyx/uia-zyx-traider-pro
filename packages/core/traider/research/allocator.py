"""Распределение капитала между идеями внутридневной торговли.

Задача, которую решает модуль
-----------------------------
Нужны **много мелких сделок** в течение дня, но при этом «всё может уйти в одну
бумагу при сильном сигнале». Эти два требования не противоречат друг другу,
если разделить **размер ставки** и **разрешение на концентрацию**:

* базовый вес — риск-паритет по ATR: инструмент с вдвое большей волатильностью
  получает вдвое меньший вес, поэтому вклад в риск одинаковый;
* концентрация — отдельное решение, которое принимается только при выполнении
  всех условий сразу: сигнал в верхнем квантиле, подтверждение объёмом,
  положительная нижняя граница edge и ликвидность бара;
* если условие не выполнено, капитал распределяется по правилу риск-паритета
  с ограничением на бумагу.

Чего модуль не делает
---------------------
Не придумывает цены, не берёт плечо, не открывает короткие позиции без явного
флага, не обходит лимиты `risk_profiles`: итоговые веса всегда дополнительно
проверяются :func:`project_weights` — той же функцией, что используют бэктест и
ручная заявка.

Логика причинности: аллокатор получает только те величины, которые известны на
баре решения (сигнал бара ``t``, ATR бара ``t``, оборот бара ``t``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

ALLOCATOR_IMPL_VERSION = "1"

#: Насколько «уверенность» должна превышать медиану ранга, чтобы включить
#: концентрированный режим. 0.85 — верхние ~15% сигналов.
DEFAULT_CONVICTION_PERCENTILE = 0.85

#: Максимальная доля капитала в одной идее в обычном режиме.
DEFAULT_MAX_SINGLE_WEIGHT = 0.25

#: Потолок для концентрированного режима: «всё в одну бумагу» разрешено, но не
#: больше этой доли, чтобы не остаться без денег на комиссию и следующий вход.
DEFAULT_CONCENTRATION_CAP = 1.0

#: Минимальная доля денег, которая всегда остаётся (комиссия, проскальзывание).
DEFAULT_CASH_BUFFER = 0.01

#: Участие в объёме бара: выше — исполнение становится фикцией.
DEFAULT_MAX_PARTICIPATION = 0.01


@dataclass(frozen=True, slots=True)
class AllocatorParams:
    """Правила распределения капитала.

    Все значения — доли капитала, кроме ``min_trade_notional`` (рубли) и
    ``max_positions`` (штук). Проверки в ``__post_init__`` не дают собрать
    бессмысленный набор: отрицательный вес или буфер больше 1.
    """

    gross_cap: float = 0.95
    max_single_weight: float = DEFAULT_MAX_SINGLE_WEIGHT
    concentration_cap: float = DEFAULT_CONCENTRATION_CAP
    conviction_percentile: float = DEFAULT_CONVICTION_PERCENTILE
    cash_buffer: float = DEFAULT_CASH_BUFFER
    max_positions: int = 8
    min_trade_notional: float = 5_000.0
    max_participation: float = DEFAULT_MAX_PARTICIPATION
    #: Вес считается обратно пропорционально ATR: True — риск-паритет.
    risk_parity: bool = True
    #: Требовать подтверждения объёмом для концентрированного режима.
    require_volume_confirmation: bool = True
    volume_confirmation: float = 1.3
    #: Требовать неотрицательной нижней границы edge.
    require_positive_edge: bool = True
    allow_short: bool = False

    def __post_init__(self) -> None:
        if not 0 < self.gross_cap <= 1:
            raise ValueError("gross_cap must be in (0, 1]")
        if not 0 < self.max_single_weight <= 1:
            raise ValueError("max_single_weight must be in (0, 1]")
        if not self.max_single_weight <= self.concentration_cap <= 1:
            raise ValueError("concentration_cap must be >= max_single_weight and <= 1")
        if not 0 <= self.cash_buffer < 1:
            raise ValueError("cash_buffer must be in [0, 1)")
        if not 0 < self.conviction_percentile <= 1:
            raise ValueError("conviction_percentile must be in (0, 1]")
        if self.max_positions < 1:
            raise ValueError("max_positions must be >= 1")
        if not 0 < self.max_participation <= 1:
            raise ValueError("max_participation must be in (0, 1]")
        if self.min_trade_notional < 0:
            raise ValueError("min_trade_notional must be >= 0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "gross_cap": round(float(self.gross_cap), 6),
            "max_single_weight": round(float(self.max_single_weight), 6),
            "concentration_cap": round(float(self.concentration_cap), 6),
            "conviction_percentile": round(float(self.conviction_percentile), 6),
            "cash_buffer": round(float(self.cash_buffer), 6),
            "max_positions": int(self.max_positions),
            "min_trade_notional": round(float(self.min_trade_notional), 2),
            "max_participation": round(float(self.max_participation), 6),
            "risk_parity": bool(self.risk_parity),
            "require_volume_confirmation": bool(self.require_volume_confirmation),
            "volume_confirmation": round(float(self.volume_confirmation), 6),
            "require_positive_edge": bool(self.require_positive_edge),
            "allow_short": bool(self.allow_short),
        }


@dataclass(slots=True)
class Candidate:
    """Одна идея на бар решения.

    ``score`` — прогноз модели или ранг правила; ``atr_pct`` — волатильность в
    долях цены (обязательна: без неё риск-паритет вырождается). ``edge_lower_bps``
    приходит из скринера: это нижняя граница среднего результата по независимым
    сессиям, а не точечная оценка.
    """

    instrument_id: str
    score: float
    atr_pct: float
    price: float
    rel_volume: float = 1.0
    bar_volume: float = 0.0
    edge_lower_bps: float | None = None
    lot_size: int = 1
    tradable: bool = True

    def eligible(self) -> bool:
        return (
            self.tradable
            and np.isfinite(self.score)
            and np.isfinite(self.atr_pct)
            and self.atr_pct > 0
            and self.price > 0
            and self.lot_size >= 1
        )


@dataclass(slots=True)
class Allocation:
    """Решение аллокатора по одному бару."""

    weights: dict[str, float]
    cash_weight: float
    mode: str  # "diversified" | "concentrated" | "flat"
    reason: str
    ranked: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "weights": {key: round(value, 6) for key, value in self.weights.items()},
            "cash_weight": round(float(self.cash_weight), 6),
            "mode": self.mode,
            "reason": self.reason,
            "ranked": list(self.ranked),
            "rejected": list(self.rejected),
        }


def _percentile_rank(values: Sequence[float]) -> list[float]:
    """Ранг значения в [0, 1]; при равных значениях — средний ранг."""
    count = len(values)
    if count == 0:
        return []
    if count == 1:
        return [1.0]
    order = np.argsort(np.asarray(values, dtype=np.float64), kind="stable")
    ranks = np.empty(count, dtype=np.float64)
    sorted_values = np.asarray(values, dtype=np.float64)[order]
    start = 0
    while start < count:
        end = start
        while end + 1 < count and sorted_values[end + 1] == sorted_values[start]:
            end += 1
        average = (start + end) / 2.0
        ranks[order[start : end + 1]] = average
        start = end + 1
    return (ranks / (count - 1)).tolist()


def _liquidity_cap(candidate: Candidate, *, capital: float, params: AllocatorParams) -> float:
    """Максимальный вес, при котором участие в объёме бара остаётся допустимым."""
    if candidate.bar_volume <= 0 or candidate.price <= 0:
        return 0.0
    notional_cap = candidate.bar_volume * params.max_participation * candidate.price
    if capital <= 0:
        return 0.0
    return float(notional_cap / capital)


def allocate(
    candidates: Iterable[Candidate],
    *,
    capital: float,
    params: AllocatorParams | None = None,
) -> Allocation:
    """Распределить капитал на одном баре решения.

    Порядок шагов:
    1. отбросить неторгуемые идеи (и записать причину);
    2. отсортировать по score и ограничить ``max_positions``;
    3. проверить концентрированный режим: лидер проходит все подтверждения и
       получает ``concentration_cap``;
    4. иначе — риск-паритет: вес ∝ 1/ATR, ограниченный ``max_single_weight`` и
       ликвидностью бара;
    5. нормировать сумму к ``gross_cap`` и оставить ``cash_buffer``.
    """
    cfg = params or AllocatorParams()
    if capital <= 0:
        return Allocation({}, 1.0, "flat", "Капитал не задан: распределение невозможно")

    rejected: list[dict[str, Any]] = []
    pool: list[Candidate] = []
    for candidate in candidates:
        if not candidate.eligible():
            rejected.append(
                {
                    "instrument_id": candidate.instrument_id,
                    "reason": "нет цены, объёма или волатильности: идея не исполнима",
                }
            )
            continue
        if candidate.score <= 0 and not cfg.allow_short:
            rejected.append(
                {
                    "instrument_id": candidate.instrument_id,
                    "reason": "отрицательный прогноз: покупка не открывается",
                }
            )
            continue
        pool.append(candidate)

    if not pool:
        return Allocation(
            {}, 1.0, "flat", "Нет идей с положительным прогнозом", rejected=rejected
        )

    pool.sort(key=lambda item: (-item.score, item.instrument_id))
    ranked_scores = _percentile_rank([item.score for item in pool])
    conviction = {item.instrument_id: ranked_scores[index] for index, item in enumerate(pool)}
    pool = pool[: cfg.max_positions]

    leader = pool[0]
    leader_conviction = conviction.get(leader.instrument_id, 0.0)
    concentration_reasons: list[str] = []
    if leader_conviction >= cfg.conviction_percentile:
        concentration_reasons.append(
            f"сигнал в верхнем квантиле (ранг {leader_conviction:.2f} ≥ "
            f"{cfg.conviction_percentile:.2f})"
        )
    else:
        concentration_reasons.append(
            f"ранг сигнала {leader_conviction:.2f} ниже порога {cfg.conviction_percentile:.2f}"
        )
    if cfg.require_volume_confirmation:
        if leader.rel_volume >= cfg.volume_confirmation:
            concentration_reasons.append(
                f"объём подтверждает ({leader.rel_volume:.2f}× ≥ {cfg.volume_confirmation:.2f}×)"
            )
        else:
            concentration_reasons.append(
                f"объёма недостаточно ({leader.rel_volume:.2f}× < {cfg.volume_confirmation:.2f}×)"
            )
    if cfg.require_positive_edge:
        if leader.edge_lower_bps is not None and leader.edge_lower_bps > 0:
            concentration_reasons.append(
                f"нижняя граница edge положительна ({leader.edge_lower_bps:.1f} б.п.)"
            )
        else:
            bound = (
                "не рассчитана"
                if leader.edge_lower_bps is None
                else f"{leader.edge_lower_bps:.1f} б.п."
            )
            concentration_reasons.append(f"нижняя граница edge не подтверждена ({bound})")
    liquidity = _liquidity_cap(leader, capital=capital, params=cfg)
    concentration_reasons.append(
        f"ликвидность бара допускает вес до {liquidity * 100:.1f}% капитала"
    )

    allowed = (
        leader_conviction >= cfg.conviction_percentile
        and (
            not cfg.require_volume_confirmation
            or leader.rel_volume >= cfg.volume_confirmation
        )
        and (
            not cfg.require_positive_edge
            or (leader.edge_lower_bps is not None and leader.edge_lower_bps > 0)
        )
        and liquidity > 0
    )

    if allowed:
        weight = min(cfg.concentration_cap, liquidity, cfg.gross_cap)
        weight = max(0.0, weight)
        if weight > 0:
            gross = weight
            cash = max(cfg.cash_buffer, 1.0 - gross)
            reason = "Концентрация в одну идею: " + "; ".join(concentration_reasons)
            return Allocation(
                {leader.instrument_id: round(weight, 6)},
                round(cash, 6),
                "concentrated",
                reason,
                ranked=_ranked_payload(pool, conviction, {leader.instrument_id: weight}),
                rejected=rejected,
            )

    # ---- диверсифицированный режим -------------------------------------
    inverse_vol = np.asarray(
        [1.0 / item.atr_pct if cfg.risk_parity else 1.0 for item in pool],
        dtype=np.float64,
    )
    raw = inverse_vol / inverse_vol.sum() if inverse_vol.sum() > 0 else np.full(len(pool), 1.0 / len(pool))
    capacity = np.asarray(
        [
            min(cfg.max_single_weight, _liquidity_cap(item, capital=capital, params=cfg))
            for item in pool
        ],
        dtype=np.float64,
    )
    weights = np.asarray(
        [min(float(raw[index]), float(capacity[index])) for index in range(len(pool))],
        dtype=np.float64,
    )
    # Если потолок отрезал часть суммы, остаток раздаётся пропорционально
    # недобранной ёмкости — иначе деньги простаивали бы без причины.
    target = min(cfg.gross_cap, 1.0 - cfg.cash_buffer)
    # Сначала привести сумму к целевому валовому весу, затем добирать остаток в
    # пределах ёмкости. Без этого шага риск-паритет (сумма 1.0) игнорировал
    # ``gross_cap`` и оставлял позицию без денежного буфера.
    if float(weights.sum()) > target and float(weights.sum()) > 0:
        weights = weights * (target / float(weights.sum()))
    for _ in range(4):
        deficit = target - float(weights.sum())
        if deficit <= 1e-9:
            break
        room = np.clip(capacity - weights, 0.0, None)
        if float(room.sum()) <= 1e-12:
            break
        weights = weights + np.minimum(room, room / room.sum() * deficit)
    weights = np.round(np.clip(weights, 0.0, capacity), 6)
    if float(weights.sum()) > target:
        weights = np.round(weights * (target / float(weights.sum())), 6)

    # Минимальный размер сделки: идея дешевле порога не исполняется, а её вес
    # остаётся деньгами. Это не «оптимизация», а отказ от сделки, которая
    # съедается комиссией.
    dropped: list[str] = []
    for index, item in enumerate(pool):
        if weights[index] * capital < cfg.min_trade_notional:
            if weights[index] > 0:
                dropped.append(item.instrument_id)
            weights[index] = 0.0
    kept = {
        pool[index].instrument_id: float(weights[index])
        for index in range(len(pool))
        if weights[index] > 0
    }
    gross = float(sum(kept.values()))
    if gross <= 0:
        return Allocation(
            {},
            1.0,
            "flat",
            "Все идеи меньше минимального размера сделки",
            rejected=rejected,
        )
    cash = round(max(cfg.cash_buffer, 1.0 - gross), 6)
    reason_parts = [
        f"Риск-паритет по ATR на {len(kept)} идеях",
        f"валовая доля {gross * 100:.1f}%",
    ]
    if dropped:
        reason_parts.append(f"отброшено по минимальному размеру: {', '.join(dropped)}")
    reason_parts.append("концентрация не разрешена: " + "; ".join(concentration_reasons))
    return Allocation(
        kept,
        cash,
        "diversified",
        ". ".join(reason_parts),
        ranked=_ranked_payload(pool, conviction, kept),
        rejected=rejected,
    )


def _ranked_payload(
    pool: Sequence[Candidate],
    conviction: Mapping[str, float],
    weights: Mapping[str, float],
) -> list[dict[str, Any]]:
    return [
        {
            "instrument_id": item.instrument_id,
            "score": round(float(item.score), 6),
            "conviction": round(float(conviction.get(item.instrument_id, 0.0)), 6),
            "atr_pct": round(float(item.atr_pct), 6),
            "rel_volume": round(float(item.rel_volume), 6),
            "edge_lower_bps": (
                None if item.edge_lower_bps is None else round(float(item.edge_lower_bps), 2)
            ),
            "weight": round(float(weights.get(item.instrument_id, 0.0)), 6),
        }
        for item in pool
    ]


def project_weights(
    weights: Mapping[str, float],
    *,
    gross_cap: float,
    max_single_weight: float,
) -> dict[str, float]:
    """Привести веса к лимитам профиля, не меняя их относительных пропорций.

    Используется после аллокатора и в бэктесте: даже если аллокатор вернул
    «100% в одну бумагу», профиль риска с ``max_single_weight=0.25`` не даст
    открыть больше. Это не дублирование логики, а последний рубеж.
    """
    clean = {
        str(key): max(0.0, float(value))
        for key, value in weights.items()
        if np.isfinite(float(value)) and float(value) > 0
    }
    total = float(sum(clean.values()))
    if total <= 0:
        return {}
    clipped = {key: min(value, max_single_weight) for key, value in clean.items()}
    subtotal = float(sum(clipped.values()))
    if subtotal <= 0:
        return {}
    if subtotal > gross_cap:
        scale = gross_cap / subtotal
        clipped = {key: round(value * scale, 6) for key, value in clipped.items()}
    return clipped


def turnover_of(previous: Mapping[str, float], current: Mapping[str, float]) -> float:
    """Оборот ребалансировки: сумма абсолютных изменений весов."""
    keys = set(previous) | set(current)
    return float(sum(abs(float(current.get(key, 0.0)) - float(previous.get(key, 0.0))) for key in keys))


__all__ = [
    "ALLOCATOR_IMPL_VERSION",
    "DEFAULT_CASH_BUFFER",
    "DEFAULT_CONCENTRATION_CAP",
    "DEFAULT_CONVICTION_PERCENTILE",
    "DEFAULT_MAX_PARTICIPATION",
    "DEFAULT_MAX_SINGLE_WEIGHT",
    "Allocation",
    "AllocatorParams",
    "Candidate",
    "allocate",
    "project_weights",
    "turnover_of",
]
