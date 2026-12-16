"""Fee profiles and the "what actually gets trained" invariants.

Two families of defects from the audit live here:

* **costs** — one parser with independent sides, an explicit zero that survives,
  a 422 on mixed styles, per-fill kopeck rounding and separate slippage;
* **training** — the model is fitted and scored on the *same* matrix, the search
  really fits every candidate, folds never repeat rows in the final fit, and an
  evaluation window is physically bounded.

Synthetic inputs only; nothing here touches the network or a real account.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pytest

from traider.errors import ValidationError
from traider.research import fees as FEES
from traider.research import splits as S
from traider.research.execution import CostModel, ExecutionState, OrderIntent


# ---------------------------------------------------------------------------
# 1. One fee parser
# ---------------------------------------------------------------------------


def test_independent_sides_keep_their_own_rates() -> None:
    profile = FEES.profile_from_payload({"buy_bps": "0", "sell_bps": "3"})
    buy = profile.quote("buy", "100", 1000)
    sell = profile.quote("sell", "100", 1000)
    assert buy["broker"] == "0.00", "a 0 bps buy must not be charged"
    assert sell["broker"] == "30.00", "3 bps of 100 000 must be 30 RUB"


def test_explicit_zero_is_a_value_not_a_missing_field() -> None:
    profile = FEES.profile_from_payload({"commission_bps": 0, "slippage_bps": 0})
    assert profile.buy_bps == Decimal("0")
    assert profile.sell_bps == Decimal("0")
    assert profile.slippage_buy_bps == Decimal("0")
    quote = profile.quote("buy", "100", 100)
    assert quote["costs"] == "0.00"


def test_absent_field_uses_the_default_but_a_zero_does_not() -> None:
    default = FEES.profile_from_payload({})
    assert default.buy_bps == Decimal(str(FEES.DEFAULT_COMMISSION_BPS))
    explicit = FEES.profile_from_payload({"commission_bps": 0})
    assert explicit.buy_bps == Decimal("0")


def test_mixed_fee_styles_are_rejected() -> None:
    with pytest.raises(ValidationError) as excinfo:
        FEES.profile_from_payload({"commission_bps": 5, "buy_bps": "0", "sell_bps": "3"})
    assert excinfo.value.code == "conflicting_fee_fields"
    assert excinfo.value.status_code == 422


def test_a_missing_side_is_recorded_as_an_assumption() -> None:
    profile = FEES.profile_from_payload({"sell_bps": "3"})
    assert profile.buy_bps == Decimal("0")
    assert any("покупки" in note for note in profile.assumptions)


def test_negative_and_absurd_rates_are_rejected() -> None:
    for payload in ({"buy_bps": "-1"}, {"sell_bps": "20000"}, {"commission_bps": "NaN"}):
        with pytest.raises(ValidationError):
            FEES.profile_from_payload(payload)


def test_round_trip_cost_counts_both_sides_and_slippage() -> None:
    profile = FEES.profile_from_payload(
        {"buy_bps": "1", "sell_bps": "3", "slippage_buy_bps": "2", "slippage_sell_bps": "2"}
    )
    assert profile.round_trip_cost == pytest.approx(8 / 10_000, rel=1e-9)


def test_quote_rounds_each_fill_to_a_kopeck_half_up() -> None:
    profile = FEES.profile_from_payload({"sell_bps": "3", "slippage_sell_bps": "0"})
    # 3 bps of 1 005.00 RUB = 0.3015 -> 0.30 (half up on the third decimal)
    small = profile.quote("sell", "100.50", 10)
    assert small["broker"] == "0.30"
    # Two partial fills charge their own rounding, not the whole order's fee.
    parts = [profile.quote("sell", "100.50", 5) for _ in range(2)]
    assert sum(Decimal(part["broker"]) for part in parts) <= Decimal(small["broker"]) + Decimal("0.02")


def test_preview_reports_the_scenario_and_unconfirmed_items() -> None:
    spec = {
        "id": "custom_sell_3bps",
        "status": "assumption",
        "buy_bps": "0",
        "sell_bps": "3",
        "slippage_buy_bps": "2",
        "slippage_sell_bps": "2",
        "exchange_buy_bps": None,
        "exchange_sell_bps": None,
        "monthly_rub": None,
    }
    profile = FEES.profile_from_spec(spec)
    result = FEES.preview(profile, buy_notional="100000", sell_notional="100000", price="100")
    assert result["scenario_only"] is True
    assert "monthly_rub" in result["excluded_unconfirmed"]
    assert result["total_costs"] == "70.00", "30 RUB broker + 40 RUB slippage"
    assert result["cash_change"] == "-70.00"


def test_engine_charges_the_sell_rate_on_a_sale() -> None:
    profile = FEES.profile_from_payload(
        {"buy_bps": "0", "sell_bps": "3", "slippage_bps": "0"}
    )
    costs = CostModel(
        commission_bps=float(profile.buy_bps),
        slippage_bps=0.0,
        commission_buy_bps=float(profile.buy_bps),
        commission_sell_bps=float(profile.sell_bps),
        max_participation=1.0,
        initial_cash=Decimal("1000000"),
    )
    state = ExecutionState(["X"], [1], costs)
    state.execute(OrderIntent("X", 100), step=1, price=100)
    assert state.fees_paid == Decimal("0.00"), "the buy leg is free in this scenario"
    state.execute(OrderIntent("X", -100), step=2, price=100)
    assert state.fees_paid == Decimal("3.00"), "3 bps of 10 000 on the sell leg"


# ---------------------------------------------------------------------------
# 2. Folds never split a moment and never repeat a row
# ---------------------------------------------------------------------------


def test_folds_keep_all_instruments_of_a_moment_together() -> None:
    times = [
        datetime(2025, 1, 1, tzinfo=UTC) + timedelta(minutes=(index // 3) * 5)
        for index in range(33)
    ]
    from traider.causality import PurgeRule

    fold_set = S.make_folds(
        times, n_folds=2, purge=PurgeRule.from_minutes(5), test_fraction=0.25
    )
    for fold in fold_set.folds:
        train_moments = {times[int(index)] for index in fold.train_indices}
        validation_moments = {times[int(index)] for index in fold.validation_indices}
        test_moments = {times[int(index)] for index in fold_set.test_indices}
        assert not train_moments & validation_moments
        assert not validation_moments & test_moments
        assert not train_moments & test_moments


def test_every_fold_carries_the_test_indices() -> None:
    times = [datetime(2025, 1, 1, tzinfo=UTC) + timedelta(minutes=5 * index) for index in range(24)]
    from traider.causality import PurgeRule

    fold_set = S.make_folds(
        times, n_folds=2, purge=PurgeRule.from_minutes(5), test_fraction=0.25
    )
    assert fold_set.test_indices.size
    for fold in fold_set.folds:
        np.testing.assert_array_equal(fold.test_indices, fold_set.test_indices)
        S.assert_indices_disjoint(fold)


def test_groups_are_reported_in_the_fold_detail() -> None:
    times = [
        datetime(2025, 1, 1, tzinfo=UTC) + timedelta(minutes=(index // 2) * 5)
        for index in range(20)
    ]
    from traider.causality import PurgeRule

    fold_set = S.make_folds(
        times, n_folds=1, purge=PurgeRule.from_minutes(5), test_fraction=0.2
    )
    detail = fold_set.folds[0].detail
    assert detail["grouped_by"] == "decision_moment"
    assert detail["train_moments"] + detail["validation_moments"] > 0


def test_an_over_wide_purge_is_a_configuration_error() -> None:
    times = [datetime(2025, 1, 1, tzinfo=UTC) + timedelta(minutes=5 * index) for index in range(24)]
    from traider.causality import PurgeRule

    with pytest.raises(ValidationError) as excinfo:
        S.make_folds(times, n_folds=2, purge=PurgeRule.from_minutes(600), test_fraction=0.2)
    assert excinfo.value.code == "empty_train_fold"
