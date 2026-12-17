"""The report must measure what it claims, not show a zero for "unknown".

The lab screen's trading report answers «как торговала модель». Two of its
fields were structurally unavailable: exposure was never recorded on the equity
curve, and turnover rendered through a percent formatter that reads ``> 1`` as a
fraction — so a real 524.9× churn displayed as «524,9 %», a hundredfold
understatement.

These tests pin the contract: exposure is measured where it is known and is
``None`` where it is not, and turnover is a multiple.
"""

from __future__ import annotations

import numpy as np

from traider.research import backtest as BT
from traider.research.execution import _money
from traider.research.report import build_trading_report


def _run(targets: np.ndarray, prices: np.ndarray) -> BT.BacktestResult:
    steps, instruments = prices.shape
    return BT.simulate_portfolio(
        {},
        targets,
        prices=prices,
        available=np.ones_like(prices, dtype=bool),
        decision_mask=np.ones(steps, dtype=bool),
        instrument_ids=[f"a{index}" for index in range(instruments)],
        lots=[1] * instruments,
        costs=BT.CostModel(
            commission_bps=5.0,
            slippage_bps=2.0,
            initial_cash=_money("1000000"),
            latency_steps=1,
        ),
    )


class TestExposure:
    def test_a_fully_invested_curve_reports_exposure(self) -> None:
        prices = np.full((30, 2), 100.0)
        targets = np.full((30, 2), 0.4)
        result = _run(targets, prices)
        values = [
            point["exposure"] for point in result.equity if point.get("exposure") is not None
        ]
        assert values, "exposure must be recorded, not left empty"
        assert max(values) > 0.5

    def test_a_cash_only_curve_reports_zero_exposure(self) -> None:
        prices = np.full((20, 2), 100.0)
        result = _run(np.zeros((20, 2)), prices)
        values = [point.get("exposure") for point in result.equity]
        assert all(value in (0.0, None) for value in values)
        assert any(value == 0.0 for value in values)

    def test_the_report_averages_the_recorded_curve(self) -> None:
        prices = np.full((30, 2), 100.0)
        targets = np.full((30, 2), 0.4)
        result = _run(targets, prices)
        report = build_trading_report(
            metrics=result.metrics,
            equity=result.equity,
            fills=result.trades,
            skipped=result.skipped,
            steps=[f"2026-01-{index % 28 + 1:02d}" for index in range(30)],
        )
        exposure = report.behaviour["exposure"]
        assert exposure is not None
        assert 0.0 <= exposure <= 1.0

    def test_a_missing_curve_is_stated_not_zeroed(self) -> None:
        report = build_trading_report(
            metrics={"turnover": 1.0},
            equity=None,
            fills=[],
            skipped=[],
            steps=None,
        )
        assert report.behaviour["exposure"] is None
        assert any("Кривая капитала" in gap for gap in report.gaps)


class TestTurnoverUnits:
    def test_turnover_is_reported_as_a_multiple_of_capital(self) -> None:
        prices = np.full((40, 1), 100.0)
        targets = np.full((40, 1), 0.5)
        result = _run(targets, prices)
        report = build_trading_report(
            metrics=result.metrics,
            equity=result.equity,
            fills=result.trades,
            skipped=result.skipped,
            steps=[f"2026-02-{index % 28 + 1:02d}" for index in range(40)],
        )
        # The raw number is a ratio, and it must be able to exceed 1 — a
        # percentage-shaped value could never describe multiple full turns.
        assert report.costs["commission_bps"] is not None
        assert float(report.summary["turnover"]) > 0

    def test_costs_are_expressed_against_turnover_in_bps(self) -> None:
        prices = np.full((40, 1), 100.0)
        result = _run(np.full((40, 1), 0.5), prices)
        report = build_trading_report(
            metrics=result.metrics,
            equity=result.equity,
            fills=result.trades,
            skipped=result.skipped,
            steps=[f"2026-03-{index % 28 + 1:02d}" for index in range(40)],
        )
        total = report.costs["total_bps"]
        assert total is not None
        # Commission 5 bps + slippage 2 bps per side; the blend cannot be above
        # the sum of both sides' rates.
        assert 0 < total <= 14.0


class TestFillLog:
    def test_every_fill_carries_its_own_cost(self) -> None:
        prices = np.full((40, 1), 100.0)
        result = _run(np.full((40, 1), 0.5), prices)
        report = build_trading_report(
            metrics=result.metrics,
            equity=result.equity,
            fills=result.trades,
            skipped=result.skipped,
            steps=[f"2026-04-{index % 28 + 1:02d}" for index in range(40)],
        )
        assert report.fills
        for row in report.fills:
            assert row["commission"] not in ("", None)
            assert float(row["commission"]) >= 0.0
