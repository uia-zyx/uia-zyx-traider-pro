"""The research protocol of spec §8: enough history, stress, three verdicts.

The programme is fixed **before** any result is seen, and this module enforces
that order instead of documenting it:

* **history** — the first cycle needs at least 24 untouched months before a
  six-month holdout (12 months of initial history plus four independent
  quarters). A dataset shorter than that is reported as ``insufficient`` with
  the exact deficit, never stretched or resampled;
* **attempts** — every configuration counts, including rejected ones, screener
  fits and automatic restarts, with a starting ceiling of 24;
* **stress** — the declared list of shocks (double slippage, one extra bar of
  latency, 1 % participation, 3 bps on both sides, 30 bps on the sell and the
  combined scenario) is returned as a plan; each one changes a *cost* input, not
  the objective;
* **verdicts** — correctness of the calculation, achievement of the target over
  a concrete period, and readiness for paper are **three separate answers**. A
  return above 100 % with a broken assumption is not a pass, and missing data is
  «Недостаточно данных», not zero.

Nothing here computes market results. It states what can and cannot be concluded
from the data that actually exists.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable, Sequence

RESEARCH_PROTOCOL_VERSION = "1"

#: The target of the programme: strictly more than 100 % net over six months.
TARGET_RETURN = 1.0
TARGET_OPERATOR = ">"
HOLDOUT_MONTHS = 6
MIN_PRE_HOLDOUT_MONTHS = 24
MIN_VALIDATION_FOLDS = 4
VALIDATION_MONTHS_PER_FOLD = 3
MAX_TRIAL_CONFIGS = 24
MAX_HEAVY_JOBS = 1
SEEDS = (42, 43, 44)

#: Monthly compounding rate equivalent to doubling in six months (reference).
MONTHLY_RATE_FOR_TARGET = (1.0 + TARGET_RETURN) ** (1.0 / HOLDOUT_MONTHS) - 1.0

#: Verdict states (the UI shows the Russian label from ``VERDICT_LABELS``).
VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"
VERDICT_INSUFFICIENT = "insufficient"

VERDICT_LABELS: dict[str, str] = {
    VERDICT_PASS: "Да",
    VERDICT_FAIL: "Нет",
    VERDICT_INSUFFICIENT: "Недостаточно данных",
}


@dataclass(frozen=True, slots=True)
class StressScenario:
    """One declared shock. It changes costs, latency or liquidity — never risk."""

    scenario_id: str
    label: str
    slippage_multiplier: float = 1.0
    added_latency_bars: int = 0
    max_participation: float | None = None
    buy_bps: str | None = None
    sell_bps: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "label": self.label,
            "slippage_multiplier": float(self.slippage_multiplier),
            "added_latency_bars": int(self.added_latency_bars),
            "max_participation": self.max_participation,
            "buy_bps": self.buy_bps,
            "sell_bps": self.sell_bps,
            "changes": "стоимость исполнения",
            "risk_unchanged": True,
        }


#: The stress list of spec §8, in the declared order.
STRESS_SCENARIOS: tuple[StressScenario, ...] = (
    StressScenario("baseline", "Базовый сценарий"),
    StressScenario("impact", "Двойное проскальзывание", slippage_multiplier=2.0),
    StressScenario("slower", "Дополнительный бар задержки", added_latency_bars=1),
    StressScenario("thin", "Участие 1 % объёма", max_participation=0.01),
    StressScenario("both_sides", "3 б.п. на обе стороны", buy_bps="3", sell_bps="3"),
    StressScenario("tariff_sensitivity", "Продажа 30 б.п.", sell_bps="30"),
    StressScenario(
        "combined",
        "Ликвидность, задержка и проскальзывание вместе",
        slippage_multiplier=2.0,
        added_latency_bars=1,
        max_participation=0.01,
    ),
)


@dataclass(slots=True)
class HistoryAssessment:
    """How much untouched history exists, and what is missing for the protocol."""

    first_ts: str | None = None
    last_ts: str | None = None
    months: float = 0.0
    trading_days: int = 0
    instruments: int = 0
    bars: int = 0
    min_pre_holdout_months: int = MIN_PRE_HOLDOUT_MONTHS
    holdout_months: int = HOLDOUT_MONTHS
    sufficient: bool = False
    deficit_months: float = 0.0
    message: str = ""
    next_steps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "first_ts": self.first_ts,
            "last_ts": self.last_ts,
            "months": round(float(self.months), 2),
            "trading_days": int(self.trading_days),
            "instruments": int(self.instruments),
            "bars": int(self.bars),
            "min_pre_holdout_months": int(self.min_pre_holdout_months),
            "holdout_months": int(self.holdout_months),
            "required_months": int(self.min_pre_holdout_months + self.holdout_months),
            "sufficient": bool(self.sufficient),
            "deficit_months": round(float(self.deficit_months), 2),
            "message": self.message,
            "next_steps": list(self.next_steps),
        }


def assess_history(
    *,
    first_ts: str | None,
    last_ts: str | None,
    trading_days: int,
    instruments: int,
    bars: int,
    min_pre_holdout_months: int = MIN_PRE_HOLDOUT_MONTHS,
    holdout_months: int = HOLDOUT_MONTHS,
) -> HistoryAssessment:
    """Compare the stored window with the protocol's requirement.

    Months are counted as calendar months between the first and last bar, because
    that is what the programme asks for ("six full calendar months"). The result
    is deliberately blunt: either the untouched window exists or the conclusion
    is «Недостаточно данных».
    """
    months = _months_between(first_ts, last_ts)
    required = float(min_pre_holdout_months + holdout_months)
    deficit = max(0.0, required - months)
    sufficient = months >= required and trading_days > 0 and instruments > 0 and bars > 0
    next_steps: list[str] = []
    if not sufficient:
        if not first_ts or not last_ts:
            next_steps.append("Загрузить историю MOEX: без дат нельзя определить глубину периода")
        elif deficit > 0:
            next_steps.append(
                f"Догрузить {deficit:.1f} мес. истории: нужно {required:.0f} мес., "
                f"есть {months:.1f} мес."
            )
        if instruments < 15:
            next_steps.append(
                f"Расширить вселенную до 15–30 бумаг: сейчас {instruments}"
            )
    message = (
        f"Достаточно: {months:.1f} мес. покрывают {required:.0f} мес. протокола"
        if sufficient
        else (
            f"Недостаточно данных: {months:.1f} мес. из {required:.0f} нужных "
            f"(не хватает {deficit:.1f} мес.)"
        )
    )
    return HistoryAssessment(
        first_ts=first_ts,
        last_ts=last_ts,
        months=months,
        trading_days=int(trading_days),
        instruments=int(instruments),
        bars=int(bars),
        min_pre_holdout_months=int(min_pre_holdout_months),
        holdout_months=int(holdout_months),
        sufficient=sufficient,
        deficit_months=deficit,
        message=message,
        next_steps=next_steps,
    )


def _months_between(first_ts: str | None, last_ts: str | None) -> float:
    start = _parse_date(first_ts)
    end = _parse_date(last_ts)
    if start is None or end is None or end <= start:
        return 0.0
    days = (end - start).days
    return days / 30.4375


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None


@dataclass(slots=True)
class AttemptLedger:
    """Every configuration that was looked at, including the rejected ones."""

    limit: int = MAX_TRIAL_CONFIGS
    attempts: list[dict[str, Any]] = field(default_factory=list)

    def add(
        self,
        *,
        kind: str,
        identifier: str,
        status: str,
        counted: bool = True,
        parameters: dict[str, Any] | None = None,
    ) -> None:
        self.attempts.append(
            {
                "kind": kind,
                "id": identifier,
                "status": status,
                "counted": bool(counted),
                "parameters": dict(parameters or {}),
            }
        )

    @property
    def used(self) -> int:
        return sum(1 for item in self.attempts if item["counted"])

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    @property
    def exhausted(self) -> bool:
        return self.used >= self.limit

    def to_dict(self) -> dict[str, Any]:
        return {
            "limit": int(self.limit),
            "used": int(self.used),
            "remaining": int(self.remaining),
            "exhausted": bool(self.exhausted),
            "attempts": list(self.attempts),
            "note": (
                "Считаются все конфигурации, включая отвергнутые и перезапущенные: "
                "иначе поправка на число попыток теряет смысл"
            ),
        }


def verdicts(
    *,
    metrics: dict[str, Any] | None,
    history: HistoryAssessment,
    attempts: AttemptLedger,
    gate_passed: bool | None = None,
    contract_ok: bool = True,
) -> dict[str, Any]:
    """The three answers of spec §8, kept separate on purpose."""
    data = dict(metrics or {})
    net = _finite(data.get("net_pnl_pct"))
    drawdown = _finite(data.get("max_drawdown"))
    correctness_reasons: list[str] = []
    if not contract_ok:
        correctness_reasons.append("Расчёт не прошёл проверку контракта исполнения")
    if data.get("causality_failures"):
        correctness_reasons.append("Есть нарушения причинности: результат недействителен")
    if data and drawdown is None:
        correctness_reasons.append("Просадка не измерена")
    correctness = VERDICT_FAIL if correctness_reasons else (
        VERDICT_PASS if data else VERDICT_INSUFFICIENT
    )

    # The attempt budget is a *statistical* caveat, not an arithmetic defect: the
    # calculation can be perfectly correct while the result was found by too many
    # tries. It is therefore reported next to the goal, not inside correctness.
    if not history.sufficient:
        goal = VERDICT_INSUFFICIENT
        goal_reason = history.message
    elif net is None:
        goal = VERDICT_INSUFFICIENT
        goal_reason = "Нет измеренного результата на изолированном периоде"
    elif net > TARGET_RETURN:
        goal = VERDICT_PASS
        goal_reason = f"Чистая доходность {net:.2%} строго выше 100 %"
        if attempts.exhausted:
            goal_reason += (
                f"; оговорка: исчерпан бюджет попыток ({attempts.used} из {attempts.limit}), "
                "результат найден перебором и требует нового нетронутого периода"
            )
    else:
        goal = VERDICT_FAIL
        goal_reason = (
            f"Чистая доходность {net:.2%} не превышает 100 %: цель не достигнута, "
            "поиск по этому же тесту не продолжается"
        )

    if gate_passed is None:
        readiness = VERDICT_INSUFFICIENT
        readiness_reason = "Модель ещё не проходила проверку допуска"
    elif gate_passed and goal == VERDICT_PASS:
        readiness = VERDICT_PASS
        readiness_reason = "Допуск пройден и цель подтверждена на изолированном периоде"
    elif gate_passed:
        readiness = VERDICT_FAIL
        readiness_reason = "Допуск пройден, но цель за период не подтверждена"
    else:
        readiness = VERDICT_FAIL
        readiness_reason = "Модель не прошла проверку допуска"

    return {
        "protocol_version": RESEARCH_PROTOCOL_VERSION,
        "target": {
            "operator": TARGET_OPERATOR,
            "return_fraction": TARGET_RETURN,
            "months": HOLDOUT_MONTHS,
            "monthly_rate_reference": round(MONTHLY_RATE_FOR_TARGET, 6),
            "note": (
                "Цель — строго больше 100 % чистыми за шесть календарных месяцев; "
                "ежемесячная ставка приведена справочно, а не как обещание"
            ),
        },
        "correctness": {
            "verdict": correctness,
            "label": VERDICT_LABELS[correctness],
            "reasons": correctness_reasons or ["Нарушений расчёта не найдено"],
        },
        "goal": {
            "verdict": goal,
            "label": VERDICT_LABELS[goal],
            "reason": goal_reason,
        },
        "paper_readiness": {
            "verdict": readiness,
            "label": VERDICT_LABELS[readiness],
            "reason": readiness_reason,
        },
        "net_pnl_pct": net,
        "max_drawdown": drawdown,
        "history_sufficient": bool(history.sufficient),
        "attempts": attempts.to_dict(),
        "note": (
            "Три вердикта не сводятся к одному: доходность выше 100 % при нарушенном "
            "расчёте не даёт допуска, а отсутствие данных не считается нулём"
        ),
    }


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


@dataclass(slots=True)
class ResearchPlan:
    """A complete statement of the programme before a single result exists."""

    history: HistoryAssessment
    attempts: AttemptLedger
    title: str = "Проверка цели: чистая доходность строго выше 100 % за 6 месяцев"
    protocol_version: str = RESEARCH_PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_version": self.protocol_version,
            "title": self.title,
            "status": "proposed_research_only",
            "goal": {
                "metric": "net_return_liquidated_after_costs_before_personal_tax",
                "operator": TARGET_OPERATOR,
                "threshold_fraction": TARGET_RETURN,
                "holdout_months": HOLDOUT_MONTHS,
                "timezone": "Europe/Moscow",
                "monthly_rate_reference": round(MONTHLY_RATE_FOR_TARGET, 6),
            },
            "history": self.history.to_dict(),
            "protocol": {
                "min_pre_holdout_months": MIN_PRE_HOLDOUT_MONTHS,
                "validation_folds": MIN_VALIDATION_FOLDS,
                "validation_months_per_fold": VALIDATION_MONTHS_PER_FOLD,
                "holdout_evaluations_per_campaign": 1,
                "seeds_for_stochastic_models": list(SEEDS),
                "max_trial_configs_including_control": MAX_TRIAL_CONFIGS,
                "max_heavy_jobs": MAX_HEAVY_JOBS,
                "baselines": ["cash", "equal_weight", "momentum", "Ridge"],
            },
            "stress": [scenario.to_dict() for scenario in STRESS_SCENARIOS],
            "attempts": self.attempts.to_dict(),
            "limits": {
                "allow_live": False,
                "allow_leverage": False,
                "allow_short": False,
                "auto_approve": False,
                "risk_unchanged_under_stress": True,
            },
            "note": (
                "Программа фиксируется до просмотра результата: даты, ставки, лимиты, "
                "seed и бюджет попыток. Финальный тест открывается один раз"
            ),
        }


def describe_plan(
    *,
    history: HistoryAssessment,
    attempts: Iterable[dict[str, Any]] = (),
    limit: int = MAX_TRIAL_CONFIGS,
) -> dict[str, Any]:
    ledger = AttemptLedger(limit=limit)
    for item in attempts:
        ledger.add(
            kind=str(item.get("kind") or "experiment"),
            identifier=str(item.get("id") or item.get("experiment_id") or ""),
            status=str(item.get("status") or "unknown"),
            counted=bool(item.get("counted", True)),
            parameters=item.get("parameters") if isinstance(item.get("parameters"), dict) else {},
        )
    return ResearchPlan(history=history, attempts=ledger).to_dict()


__all__ = [
    "HOLDOUT_MONTHS",
    "MAX_TRIAL_CONFIGS",
    "MIN_PRE_HOLDOUT_MONTHS",
    "MONTHLY_RATE_FOR_TARGET",
    "RESEARCH_PROTOCOL_VERSION",
    "STRESS_SCENARIOS",
    "TARGET_RETURN",
    "VERDICT_LABELS",
    "AttemptLedger",
    "HistoryAssessment",
    "ResearchPlan",
    "StressScenario",
    "assess_history",
    "describe_plan",
    "verdicts",
]
