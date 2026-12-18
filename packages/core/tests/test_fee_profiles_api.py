"""Fee profile and research preset endpoints.

The product must be able to explain, before a run starts:

* which rates the run will use, in percentages **and** rubles;
* that the default scenario is an assumption, not a confirmed BCS tariff;
* that a saved profile is a new version and the old one is still readable;
* which research presets are available and why one might not be.
"""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_default_profile_is_a_labelled_scenario(client: TestClient) -> None:
    response = client.get("/api/v1/fee-profiles")
    assert response.status_code == 200
    body = response.json()
    active = body["active"]
    assert active["buy_bps"] == "0"
    assert active["sell_bps"] == "3"
    assert active["is_confirmed_tariff"] is False
    assert "сценарий" in body["note"].lower()


def test_preview_separates_sides_and_reports_excluded_costs(client: TestClient) -> None:
    response = client.post(
        "/api/v1/fee-profiles/preview",
        json={
            "buy_bps": "0",
            "sell_bps": "3",
            "slippage_bps": "2",
            "buy_notional": "100000",
            "sell_notional": "100000",
            "price": "100",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["scenario_only"] is True
    # 30 RUB broker on the sell + 40 RUB slippage on both legs.
    assert body["total_costs"] == "70.00"
    assert body["cash_change"] == "-70.00"
    assert "monthly_rub" in body["excluded_unconfirmed"]
    legs = {leg["side"]: leg for leg in body["legs"]}
    assert legs["buy"]["broker"] == "0.00"
    assert legs["sell"]["broker"] == "30.00"


def test_preview_rejects_an_unknown_field(client: TestClient) -> None:
    response = client.post(
        "/api/v1/fee-profiles/preview",
        json={"buy_bps": "0", "sell_bps": "3", "commission_bps": "5"},
    )
    assert response.status_code == 422
    # A legacy-only field on the preview body is a client error, never ignored.
    assert response.json()["error"]["code"]


def test_saving_a_profile_with_mixed_styles_is_refused(client: TestClient) -> None:
    response = client.post(
        "/api/v1/fee-profiles",
        json={"label": "Смешанный", "buy_bps": "0", "sell_bps": "3", "commission_bps": "5"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "conflicting_fee_fields"


def test_a_saved_profile_creates_a_new_version(client: TestClient) -> None:
    first = client.post(
        "/api/v1/fee-profiles",
        json={"label": "Сценарий А", "buy_bps": "0", "sell_bps": "3"},
    )
    assert first.status_code == 201
    version_one = first.json()
    second = client.post(
        "/api/v1/fee-profiles",
        json={"label": "Сценарий Б", "buy_bps": "3", "sell_bps": "3"},
    )
    assert second.status_code == 201
    version_two = second.json()
    assert version_two["version"] > version_one["version"]

    listing = client.get("/api/v1/fee-profiles").json()
    assert len(listing["items"]) >= 2
    assert listing["active"]["label"] == "Сценарий Б"

    # The older version stays readable: a stored experiment may reference it.
    profile_id = version_one["profile_id"]
    old = client.get(f"/api/v1/fee-profiles/{profile_id}/{version_one['version']}")
    assert old.status_code == 200
    assert old.json()["sell_bps"] == "3"
    assert old.json()["buy_bps"] == "0"


def test_negative_rate_is_rejected_with_a_field(client: TestClient) -> None:
    response = client.post(
        "/api/v1/fee-profiles",
        json={"label": "Плохой", "buy_bps": "-1", "sell_bps": "3"},
    )
    assert response.status_code == 422
    body = response.json()["error"]
    assert body["field_errors"]
    assert body["field_errors"][0]["field"] == "buy_bps"


def test_presets_include_control_and_autonomous_hypotheses(client: TestClient) -> None:
    response = client.get("/api/v1/research/presets")
    assert response.status_code == 200
    body = response.json()
    assert body["ui_default"] == "control"
    items = body["items"]
    assert len(items) == 9
    assert sum(1 for item in items if item["aggressive"]) == 8
    assert items[0]["preset_id"] == "control"
    assert all(item["available"] for item in items)
    assert "реальная торговля отключена" in body["note"].lower()


def test_protocol_reports_insufficient_history_without_faking_a_study(client: TestClient) -> None:
    response = client.get("/api/v1/research/protocol")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "proposed_research_only"
    assert body["goal"]["threshold_fraction"] == 1.0
    assert body["goal"]["operator"] == ">"
    # No stored history in a fresh data dir: nothing can be concluded yet.
    assert body["history"]["sufficient"] is False
    assert "Недостаточно данных" in body["history"]["message"]
    assert body["protocol"]["holdout_evaluations_per_campaign"] == 1
    assert body["limits"]["allow_live"] is False
    assert body["attempts"]["limit"] == 24


def test_verdicts_never_turn_missing_data_into_zero(client: TestClient) -> None:
    body = client.get("/api/v1/research/verdicts").json()
    assert body["goal"]["verdict"] == "insufficient"
    assert body["net_pnl_pct"] is None
    assert body["paper_readiness"]["verdict"] in {"insufficient", "fail"}


def test_verdicts_count_experiments_and_screener_runs(client: TestClient, databases) -> None:
    databases.models.execute(
        "INSERT INTO experiments(experiment_id, job_id, dataset, algorithm, status, config,"
        " preflight, metrics, equity, folds, cache_stats, created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "exp_protocol_1",
            "job_1",
            "ds_1",
            "Ridge",
            "failed",
            "{}",
            "{}",
            "{}",
            "[]",
            "[]",
            "{}",
            "2026-01-01T00:00:00Z",
        ),
    )
    databases.models.execute(
        "INSERT INTO screener_runs(run_id, job_id, status, as_of, preset, horizon_min,"
        " interval_min, positions, params, created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            "scr_protocol_1",
            "job_2",
            "complete",
            "2026-01-01T00:00:00Z",
            "balanced",
            2600,
            60,
            5,
            "{}",
            "2026-01-01T00:00:00Z",
        ),
    )
    body = client.get("/api/v1/research/verdicts").json()
    ledger = body["attempts"]
    assert ledger["used"] == 2, "a failed run still spent an attempt"
    kinds = {item["kind"] for item in ledger["attempts"]}
    assert kinds == {"experiment", "screener"}


def test_every_preset_states_limits_before_the_run(client: TestClient) -> None:
    items = client.get("/api/v1/research/presets").json()["items"]
    for item in items:
        assert 0 < item["risk_per_trade"] < item["daily_loss_trigger"]
        assert item["daily_loss_trigger"] < item["drawdown_trigger"] < 1
        assert 0 < item["gross_cap"] <= 1
        assert item["position_cap"] * item["max_positions"] >= item["gross_cap"]
        assert item["rebalance_bars"] <= item["horizon_bars"]
        assert item["bar_min"] * item["horizon_bars"] <= 360
        execution = item["payload"]["execution"]
        assert execution["allow_live"] is False
        assert execution["allow_leverage"] is False
        assert execution["allow_short"] is False
        assert execution["auto_approve"] is False
        assert execution["max_participation"] <= 0.02
