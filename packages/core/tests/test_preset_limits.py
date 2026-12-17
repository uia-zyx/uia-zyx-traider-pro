"""A research preset resolves the limits; the form may not widen them.

Before this, ``researchPreset`` was an operator note: the form showed the
preset's caps in a hint, and the run used whatever ``risk_profile`` said. The
screener→lab hand-off therefore "applied" a preset that never reached the
trainer, and the same word ("консервативный") meant 5 positions in one place and
10 in another (audit §5, prompt v2 §5).
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from traider.research import presets as PRESETS


def _preflight(client: TestClient, **overrides: object) -> dict:
    body = {
        "dataset": "ds_missing",
        "algorithms": ["Ridge"],
        "preset": "technical",
        "n_folds": 4,
        "horizon_bars": 8,
        "risk_profile": "default",
        "buy_bps": "0",
        "sell_bps": "3",
    }
    body.update(overrides)
    response = client.post("/api/v1/research/preflight", json=body)
    assert response.status_code == 200, response.text
    return response.json()


class TestPresetLimits:
    def test_control_preset_caps_positions_at_its_own_number(self, client: TestClient) -> None:
        preset = PRESETS.get_preset("control")
        assert preset is not None
        body = _preflight(client, research_preset="control", top_k=99)
        applied = body["research_preset"]
        assert applied["applied"] is True
        assert applied["top_k"] == preset.max_positions
        assert applied["resolved_limits"]["max_positions"] == preset.max_positions

    def test_explicit_limit_above_the_preset_is_rejected(self, client: TestClient) -> None:
        preset = PRESETS.get_preset("control")
        assert preset is not None
        body = _preflight(
            client,
            research_preset="control",
            risk_limits={"max_position_weight": 0.99},
        )
        assert body["ready"] is False
        codes = {error["code"] for error in body["errors"]}
        assert "preset_limit_conflict" in codes

    def test_tighter_limit_is_allowed(self, client: TestClient) -> None:
        preset = PRESETS.get_preset("control")
        assert preset is not None
        body = _preflight(
            client,
            research_preset="control",
            risk_limits={"max_position_weight": 0.05},
        )
        assert "preset_limit_conflict" not in {
            error["code"] for error in body["errors"]
        }

    def test_unknown_preset_blocks_the_run(self, client: TestClient) -> None:
        body = _preflight(client, research_preset="does_not_exist")
        assert body["ready"] is False
        assert body["research_preset"]["blockers"]

    def test_all_presets_report_their_own_limits(self) -> None:
        for preset in PRESETS.build_presets():
            limits = PRESETS.risk_limits_of(preset)
            assert limits["max_positions"] == preset.max_positions
            assert limits["max_position_weight"] == preset.position_cap
            assert limits["max_gross_exposure"] == preset.gross_cap
