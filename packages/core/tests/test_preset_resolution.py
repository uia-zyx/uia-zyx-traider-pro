"""A preset must bound the run, not decorate the form.

The audit (§5) and prompt v2 (§5) both require the preset to be the hypothesis
the run actually tests. Before ``resolve_run_limits``, ``research_preset`` reached
the preflight and stopped there: the trainer used whatever ``top_k``,
``horizon_bars`` and ``rebalance_bars`` the browser sent, so a run labelled
«Контроль» could hold twice the positions its own principle allows.

These tests pin the ceiling behaviour in both directions: a request may narrow a
preset (a tighter stop is always allowed) but never widen it, and the clamp must
be visible in the result rather than applied silently.
"""

from __future__ import annotations

import pytest

from traider.errors import ValidationError
from traider.research import presets as PRESETS
from traider.research.presets import resolve_run_limits
from traider.research.rl_trainer import config_from_request as rl_config_from_request
from traider.research.trainer import config_from_request


def _trainer_request(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "dataset": "ds_test",
        "algorithms": ["Ridge"],
        "preset": "technical",
        "interval_min": 15,
        "buy_bps": "0",
        "sell_bps": "3",
    }
    body.update(overrides)
    return body


class TestResolveRunLimits:
    def test_preset_supplies_cadence_when_the_request_is_silent(self) -> None:
        resolved = resolve_run_limits("control", {})
        preset = PRESETS.get_preset("control")
        assert preset is not None
        assert resolved["horizon_bars"] == preset.horizon_bars
        assert resolved["rebalance_bars"] == preset.rebalance_bars
        assert resolved["top_k"] == preset.max_positions
        assert resolved["turnover_daily_cap"] == preset.turnover_daily_cap

    def test_top_k_is_clamped_to_max_positions(self) -> None:
        resolved = resolve_run_limits("control", {"top_k": 99})
        preset = PRESETS.get_preset("control")
        assert preset is not None
        assert resolved["top_k"] == preset.max_positions
        assert any("позиций" in note for note in resolved["notes"])

    def test_a_longer_horizon_than_the_preset_is_shortened(self) -> None:
        resolved = resolve_run_limits("control", {"horizon_bars": 64})
        preset = PRESETS.get_preset("control")
        assert preset is not None
        assert resolved["horizon_bars"] == preset.horizon_bars
        assert any("горизонт" in note for note in resolved["notes"])

    def test_rebalancing_faster_than_the_preset_is_slowed(self) -> None:
        resolved = resolve_run_limits("control", {"rebalance_bars": 1})
        preset = PRESETS.get_preset("control")
        assert preset is not None
        assert resolved["rebalance_bars"] == preset.rebalance_bars

    def test_turnover_cap_above_the_preset_is_cut(self) -> None:
        resolved = resolve_run_limits("control", {"turnover_daily_cap": 9.0})
        preset = PRESETS.get_preset("control")
        assert preset is not None
        assert resolved["turnover_daily_cap"] == preset.turnover_daily_cap
        assert any("оборот" in note for note in resolved["notes"])

    def test_narrowing_a_limit_is_kept(self) -> None:
        resolved = resolve_run_limits(
            "control", {"risk_limits": {"max_position_weight": 0.05}}
        )
        assert resolved["risk_limits"]["max_position_weight"] == pytest.approx(0.05)
        assert resolved["blocked"] == []

    def test_widening_a_limit_is_reported_not_silently_applied(self) -> None:
        resolved = resolve_run_limits(
            "control", {"risk_limits": {"max_position_weight": 0.9}}
        )
        assert resolved["blocked"]
        preset = PRESETS.get_preset("control")
        assert preset is not None
        assert resolved["risk_limits"]["max_position_weight"] == preset.position_cap

    def test_no_preset_leaves_the_request_alone(self) -> None:
        resolved = resolve_run_limits(None, {"top_k": 99})
        assert resolved["applied"] is None
        assert "top_k" not in resolved


class TestConfigParsing:
    def test_trainer_config_takes_the_preset_cadence(self) -> None:
        config = config_from_request(
            _trainer_request(research_preset="control", top_k=99, horizon_bars=99)
        )
        preset = PRESETS.get_preset("control")
        assert preset is not None
        assert config.top_k == preset.max_positions
        assert config.horizon_bars == preset.horizon_bars
        assert config.rebalance_bars == preset.rebalance_bars
        assert config.research_preset == "control"
        assert config.preset_notes

    def test_rl_config_takes_the_preset_cadence(self) -> None:
        config = rl_config_from_request(
            {
                "dataset": "ds_test",
                "algorithm": "PPO",
                "preset": "technical",
                "interval_min": 15,
                "research_preset": "rotation_30",
                "top_k": 40,
                "max_position_weight": 0.9,
                "buy_bps": "0",
                "sell_bps": "3",
            }
        )
        preset = PRESETS.get_preset("rotation_30")
        assert preset is not None
        assert config.max_positions == preset.max_positions
        assert config.max_position_weight <= preset.position_cap
        assert config.max_gross_exposure <= preset.gross_cap
        assert config.rebalance_bars == preset.rebalance_bars

    def test_unknown_preset_refuses_the_job(self) -> None:
        with pytest.raises(ValidationError) as caught:
            config_from_request(_trainer_request(research_preset="no_such_preset"))
        assert caught.value.code == "unknown_research_preset"

    def test_a_conflicting_limit_refuses_the_job(self) -> None:
        with pytest.raises(ValidationError) as caught:
            config_from_request(
                _trainer_request(
                    research_preset="control",
                    risk_limits={"max_position_weight": 0.95},
                )
            )
        assert caught.value.code == "preset_limit_conflict"

    def test_without_a_preset_nothing_changes(self) -> None:
        config = config_from_request(_trainer_request(top_k=7, horizon_bars=5))
        assert config.top_k == 7
        assert config.horizon_bars == 5
        assert config.research_preset is None
