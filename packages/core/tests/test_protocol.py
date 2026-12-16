"""The research protocol of spec §8: honest limits and three verdicts.

The audit's central question is whether "more than 100 % net in six months" can
be *checked*. These tests pin the parts that make the answer honest:

* a 15-day dataset must be reported as insufficient, with a numeric deficit —
  not stretched into a six-month story;
* every configuration counts as an attempt, including the rejected ones;
* correctness, goal and paper readiness are three separate verdicts;
* the stress list changes costs only and never raises risk.
"""

from __future__ import annotations

from traider.research import protocol as P


def _history(start: str, days: int = 500, instruments: int = 20) -> P.HistoryAssessment:
    return P.assess_history(
        first_ts=start,
        last_ts=_plus_months(start, 31),
        trading_days=days,
        instruments=instruments,
        bars=100_000,
    )


def _plus_months(start: str, months: int) -> str:
    from datetime import datetime, timedelta

    moment = datetime.fromisoformat(start.replace("Z", "+00:00"))
    return (moment + timedelta(days=int(months * 30.4375) + 2)).isoformat()


def test_short_history_is_insufficient_with_a_deficit() -> None:
    assessment = P.assess_history(
        first_ts="2026-12-01T04:00:00Z",
        last_ts="2026-12-15T19:35:00Z",
        trading_days=11,
        instruments=3,
        bars=7642,
    )
    assert assessment.sufficient is False
    assert assessment.deficit_months > 29
    assert "Недостаточно данных" in assessment.message
    assert any("Догрузить" in step for step in assessment.next_steps)
    assert any("вселенную" in step for step in assessment.next_steps)


def test_thirty_months_of_history_are_enough() -> None:
    assessment = P.assess_history(
        first_ts="2024-01-01T00:00:00Z",
        last_ts="2026-07-15T00:00:00Z",
        trading_days=600,
        instruments=20,
        bars=2_000_000,
    )
    assert assessment.sufficient is True
    assert assessment.deficit_months == 0
    assert "Достаточно" in assessment.message


def test_attempts_count_failures_and_reproduce_the_budget() -> None:
    ledger = P.AttemptLedger(limit=3)
    ledger.add(kind="experiment", identifier="exp1", status="succeeded")
    ledger.add(kind="experiment", identifier="exp2", status="failed")
    ledger.add(kind="screener", identifier="scr1", status="complete")
    assert ledger.used == 3
    assert ledger.remaining == 0
    assert ledger.exhausted is True
    payload = ledger.to_dict()
    assert payload["used"] == 3
    assert len(payload["attempts"]) == 3
    assert "включая отвергнутые" in payload["note"]


def test_goal_is_insufficient_without_history_even_with_a_great_number() -> None:
    short = P.assess_history(
        first_ts="2026-12-01T00:00:00Z",
        last_ts="2026-12-15T00:00:00Z",
        trading_days=11,
        instruments=3,
        bars=7642,
    )
    result = P.verdicts(
        metrics={"net_pnl_pct": 1.5, "max_drawdown": -0.1},
        history=short,
        attempts=P.AttemptLedger(),
    )
    assert result["goal"]["verdict"] == P.VERDICT_INSUFFICIENT
    assert result["goal"]["label"] == "Недостаточно данных"


def test_target_above_one_hundred_percent_passes_only_with_enough_history() -> None:
    result = P.verdicts(
        metrics={"net_pnl_pct": 1.2, "max_drawdown": -0.2},
        history=_history("2024-01-01T00:00:00Z"),
        attempts=P.AttemptLedger(),
    )
    assert result["goal"]["verdict"] == P.VERDICT_PASS
    assert "строго выше 100" in result["goal"]["reason"]


def test_a_result_below_target_fails_and_does_not_promise_more_search() -> None:
    result = P.verdicts(
        metrics={"net_pnl_pct": 0.15, "max_drawdown": -0.2},
        history=_history("2024-01-01T00:00:00Z"),
        attempts=P.AttemptLedger(),
    )
    assert result["goal"]["verdict"] == P.VERDICT_FAIL
    assert "не продолжается" in result["goal"]["reason"]


def test_a_broken_calculation_blocks_correctness_independently() -> None:
    result = P.verdicts(
        metrics={"net_pnl_pct": 2.0, "max_drawdown": -0.1, "causality_failures": 2},
        history=_history("2024-01-01T00:00:00Z"),
        attempts=P.AttemptLedger(),
        gate_passed=True,
    )
    assert result["correctness"]["verdict"] == P.VERDICT_FAIL
    assert result["goal"]["verdict"] == P.VERDICT_PASS
    assert result["paper_readiness"]["verdict"] == P.VERDICT_PASS
    assert any("причинности" in reason for reason in result["correctness"]["reasons"])


def test_exhausted_attempt_budget_is_a_goal_caveat_not_a_calculation_error() -> None:
    """Too many tries is a statistical warning; arithmetic can still be right."""
    ledger = P.AttemptLedger(limit=1)
    ledger.add(kind="experiment", identifier="e", status="succeeded")
    result = P.verdicts(
        metrics={"net_pnl_pct": 1.1, "max_drawdown": -0.1},
        history=_history("2024-01-01T00:00:00Z"),
        attempts=ledger,
    )
    assert result["correctness"]["verdict"] == P.VERDICT_PASS
    assert result["goal"]["verdict"] == P.VERDICT_PASS
    assert "бюджет попыток" in result["goal"]["reason"]
    assert result["attempts"]["exhausted"] is True


def test_paper_readiness_differs_from_the_goal() -> None:
    result = P.verdicts(
        metrics={"net_pnl_pct": 0.2, "max_drawdown": -0.1},
        history=_history("2024-01-01T00:00:00Z"),
        attempts=P.AttemptLedger(),
        gate_passed=True,
    )
    assert result["goal"]["verdict"] == P.VERDICT_FAIL
    assert result["paper_readiness"]["verdict"] == P.VERDICT_FAIL
    assert "цель за период не подтверждена" in result["paper_readiness"]["reason"]


def test_no_metrics_is_not_zero_return() -> None:
    result = P.verdicts(
        metrics=None,
        history=_history("2024-01-01T00:00:00Z"),
        attempts=P.AttemptLedger(),
    )
    assert result["goal"]["verdict"] == P.VERDICT_INSUFFICIENT
    assert result["net_pnl_pct"] is None


def test_stress_list_changes_costs_and_never_risk() -> None:
    for scenario in P.STRESS_SCENARIOS:
        payload = scenario.to_dict()
        assert payload["risk_unchanged"] is True
        assert payload["changes"] == "стоимость исполнения"
    identifiers = {scenario.scenario_id for scenario in P.STRESS_SCENARIOS}
    assert {
        "impact",
        "slower",
        "thin",
        "both_sides",
        "tariff_sensitivity",
        "combined",
    } <= identifiers
    combined = next(s for s in P.STRESS_SCENARIOS if s.scenario_id == "combined")
    assert combined.slippage_multiplier == 2.0
    assert combined.added_latency_bars == 1
    assert combined.max_participation == 0.01


def test_a_stress_scenario_changes_costs_but_not_risk() -> None:
    """A scenario may not 'pass' by quietly taking more risk."""
    from decimal import Decimal

    from traider.research import fees as FEES
    from traider.research import trainer as T

    config = T.TrainerConfig(
        dataset="d",
        algorithms=["Ridge"],
        fee_profile=FEES.profile_from_payload({"buy_bps": "0", "sell_bps": "3"}),
        risk_limits={"max_positions": 5},
        top_k=4,
    )
    doubled = next(s for s in P.STRESS_SCENARIOS if s.scenario_id == "impact")
    stressed = T._stressed_config(config, doubled)
    assert stressed.fee_profile.slippage_buy_bps == Decimal("4.00")
    assert stressed.risk_limits == config.risk_limits, "risk must not move"
    assert stressed.top_k == config.top_k
    thin = next(s for s in P.STRESS_SCENARIOS if s.scenario_id == "thin")
    assert T._stressed_config(config, thin).max_participation == 0.01
    both = next(s for s in P.STRESS_SCENARIOS if s.scenario_id == "both_sides")
    rates = T._stressed_config(config, both).fee_profile
    assert (rates.buy_bps, rates.sell_bps) == (Decimal("3"), Decimal("3"))


def test_stress_costs_change_the_result_they_are_measuring() -> None:
    """The scenarios must actually move the simulation, not just be listed."""
    import numpy as np

    from traider.research import fees as FEES
    from traider.research import trainer as T

    config = T.TrainerConfig(
        dataset="d",
        algorithms=["Ridge"],
        feature_ids=["ret_1"],
        initial_cash="1000000",
        fee_profile=FEES.profile_from_payload({"buy_bps": "0", "sell_bps": "3"}),
    )
    panel = _stress_panel()
    weights = np.full(panel.prices.shape[1], 1.0 / panel.prices.shape[1])
    weights = np.tile(weights, (panel.prices.shape[0], 1))
    mask = np.zeros(panel.prices.shape[0], dtype=bool)
    mask[:30] = True
    rows = T.run_stress(panel, weights, config=config, step_mask=mask)
    by_id = {row["scenario_id"]: row for row in rows}
    assert len(rows) == len(P.STRESS_SCENARIOS)
    assert all(row["status"] == "measured" for row in rows), rows
    baseline = by_id["baseline"]["net_pnl_pct"]
    assert by_id["impact"]["net_pnl_pct"] < baseline, "double slippage must cost more"
    assert by_id["tariff_sensitivity"]["net_pnl_pct"] <= baseline
    assert by_id["combined"]["net_pnl_pct"] <= baseline


def _stress_panel():
    """A tiny, always-trading panel so every scenario is measurable."""
    import numpy as np
    import polars as pl

    from traider.research import trainer as T

    steps, instruments = 40, 2
    prices = np.empty((steps, instruments), dtype=np.float64)
    for column in range(instruments):
        prices[:, column] = 100.0 + column * 10.0 + np.arange(steps) * 0.5
    features = pl.DataFrame(
        {
            "instrument_id": [f"I{column}" for _ in range(steps) for column in range(instruments)],
            "ts": list(range(steps)) * instruments,
        }
    ).sort(["ts", "instrument_id"])
    matrix = np.zeros((steps * instruments, 1), dtype=np.float64)
    labels = np.zeros(steps * instruments, dtype=np.float64)
    step_index = np.repeat(np.arange(steps), instruments)
    step_instrument = np.tile(np.arange(instruments), steps)
    return T.Panel(
        frame=features,
        feature_ids=["ret_1"],
        instrument_ids=["I0", "I1"],
        prices=prices,
        lots=[1] * instruments,
        steps=list(range(steps)),
        matrix=matrix,
        labels=labels,
        step_index=step_index,
        step_instrument=step_instrument,
        available=np.ones((steps, instruments), dtype=bool),
        tradable=np.ones((steps, instruments), dtype=bool),
    )


def test_plan_states_the_program_before_any_result() -> None:
    plan = P.describe_plan(
        history=_history("2024-01-01T00:00:00Z"),
        attempts=[{"kind": "experiment", "id": "exp-1", "status": "succeeded"}],
    )
    assert plan["status"] == "proposed_research_only"
    assert plan["goal"]["operator"] == ">"
    assert plan["goal"]["threshold_fraction"] == 1.0
    assert plan["goal"]["holdout_months"] == 6
    assert plan["protocol"]["holdout_evaluations_per_campaign"] == 1
    assert plan["protocol"]["max_trial_configs_including_control"] == 24
    assert plan["limits"]["allow_live"] is False
    assert plan["attempts"]["used"] == 1
    assert len(plan["stress"]) == len(P.STRESS_SCENARIOS)


def test_monthly_reference_rate_matches_doubling_in_six_months() -> None:
    expected = 2 ** (1 / 6) - 1
    assert abs(P.MONTHLY_RATE_FOR_TARGET - expected) < 1e-9
    assert 0.12 < P.MONTHLY_RATE_FOR_TARGET < 0.13
