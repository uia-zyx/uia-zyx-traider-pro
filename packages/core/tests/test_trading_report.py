"""Trading report tests: the numbers shown must come from recorded events."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from traider.research.execution import ExecutionState, OrderIntent
from traider.research.report import build_trading_report
from traider.research.trading_rules import TradingGate, TradingRules

BASE = datetime(2025, 3, 3, 7, 0, tzinfo=timezone.utc)


def _state() -> ExecutionState:
    from traider.research.execution import CostModel

    return ExecutionState(
        ["SBER", "GAZP"],
        [1, 1],
        CostModel(commission_bps=5.0, slippage_bps=2.0, initial_cash=Decimal("1000000")),
    )


class TestCostSplit:
    def test_commission_and_slippage_are_separate(self) -> None:
        state = _state()
        state.execute(OrderIntent("SBER", 100), step=0, price=100, volume=1e6)
        state.execute(OrderIntent("SBER", -100), step=1, price=110, volume=1e6)
        report = build_trading_report(
            metrics={
                "initial_cash": "1000000.00",
                "final_equity": "1000900.00",
                "net_pnl": "900.00",
                "net_pnl_pct": 0.0009,
                "turnover": 0.021,
                "trade_count": 2,
                "fees_paid": format(state.fees_paid, "f"),
                "commission_paid": format(
                    sum((f.commission for f in state.fill_log), Decimal("0")), "f"
                ),
                "slippage_paid": format(
                    sum((f.slippage for f in state.fill_log), Decimal("0")), "f"
                ),
            },
            equity=[{"step": 0, "equity": 1000000.0}],
            fills=state.fill_log,
            skipped=state.skipped,
            steps=[BASE, BASE + timedelta(minutes=5)],
        )
        costs = report.to_dict()["costs"]
        assert float(costs["commission_rub"]) > 0
        assert float(costs["slippage_rub"]) > 0
        # The two components must add up to the reported total.
        assert float(costs["commission_rub"]) + float(costs["slippage_rub"]) == pytest.approx(
            float(costs["total_rub"])
        )
        assert float(costs["total_bps"]) > 0


class TestBehaviour:
    def test_holding_period_and_daily_turnover(self) -> None:
        state = _state()
        state.execute(OrderIntent("SBER", 100), step=0, price=100, volume=1e6)
        state.execute(OrderIntent("SBER", -100), step=3, price=100, volume=1e6)
        steps = [BASE + timedelta(minutes=5 * index) for index in range(10)]
        report = build_trading_report(
            metrics={"initial_cash": "1000000.00", "turnover": 0.02, "trade_count": 2},
            equity=[{"step": index, "equity": 1000000.0} for index in range(10)],
            fills=state.fill_log,
            steps=steps,
        )
        holding = report.to_dict()["behaviour"]["holding_bars"]
        assert holding["average_bars"] == pytest.approx(3.0)
        assert holding["closed_trades"] == 1
        assert len(report.to_dict()["per_day"]) == 1

    def test_unavailable_metrics_are_reported_not_zeroed(self) -> None:
        report = build_trading_report(
            metrics={"initial_cash": "1000000.00", "trade_count": 0},
            equity=None,
            fills=[],
            steps=None,
        )
        payload = report.to_dict()
        assert payload["behaviour"]["exposure"] is None
        assert payload["behaviour"]["holding_bars"]["average_bars"] is None
        assert payload["gaps"], "a missing measurement must be stated"
        assert payload["summary"]["net_pnl_pct"] is None


class TestReasons:
    def test_skipped_intents_are_counted_by_reason(self) -> None:
        report = build_trading_report(
            metrics={"initial_cash": "1000000.00"},
            equity=[],
            fills=[],
            skipped=[
                {"reason": "zero_volume"},
                {"reason": "zero_volume"},
                {"reason": "insufficient_cash"},
            ],
            steps=[BASE],
        )
        reasons = {row["reason"]: row["count"] for row in report.to_dict()["reasons"]}
        assert reasons == {"zero_volume": 2, "insufficient_cash": 1}


class TestTradingGateIntegration:
    def test_gate_blocks_churn_but_allows_protective_exit(self) -> None:
        gate = TradingGate(
            rules=TradingRules(
                rebalance_bars=4,
                min_hold_bars=4,
                min_weight_band=0.025,
                turnover_daily_cap=1.0,
            )
        )
        order = ["SBER"]
        # Open a position, then immediately try to add to it.
        gate.filter(step=0, targets={"SBER": 0.3}, held={"SBER": 0.0}, instrument_order=order)
        blocked = gate.filter(
            step=1, targets={"SBER": 0.5}, held={"SBER": 0.3}, instrument_order=order
        )
        assert blocked["SBER"] == pytest.approx(0.3)
        assert gate.increases_blocked_hold == 1
        # A stop-out must pass immediately.
        exited = gate.filter(
            step=2, targets={"SBER": 0.0}, held={"SBER": 0.3}, instrument_order=order
        )
        assert exited["SBER"] == 0.0
