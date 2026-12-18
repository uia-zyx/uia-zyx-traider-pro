"""Automatic configuration is the same at preflight and job dispatch."""
from traider.routers import research
from traider.research import rl_trainer


def test_auto_configuration_uses_manifest_interval_and_rejects_manual_preset(monkeypatch):
    monkeypatch.setattr(research.trainer_module, "manifest_summary", lambda _: {"interval_min": 60})
    request = research.PreflightRequest(dataset="m", algorithms=["PPO"], auto_training=True,
        interval_min=5, preset="basic", research_preset="focus_policy", budget="quick",
        device="cpu", risk_profile="concentrated", buy_bps="0", sell_bps="3")
    resolved, job = research.resolve_automatic(request)
    assert resolved.interval_min == 60 and resolved.horizon_bars == 6
    assert resolved.research_preset is None and resolved.graph is not None
    assert "ret_72" not in resolved.feature_ids
    assert resolved.params["architecture"] == "hierarchical"
    config = rl_trainer.config_from_request(job)
    assert config.active_research and config.max_position_weight == 1
    assert config.total_timesteps == 4096 and config.n_folds == 2 and config.seeds == 1
    assert config.fee_profile.sell_bps == 3


def test_auto_configuration_uses_causal_longer_lags_on_five_minute_data(monkeypatch):
    monkeypatch.setattr(research.trainer_module, "manifest_summary", lambda _: {"interval_min": 5})
    resolved, job = research.resolve_automatic(research.PreflightRequest(
        dataset="m", algorithms=["Ridge"], auto_training=True, budget="deep"))
    assert resolved.horizon_bars == 72 and "ret_72" in resolved.feature_ids
    assert job["max_trials"] == 6 and not job["active_research"]
    assert not resolved.params

def test_auto_graph_contains_exact_features_and_correct_label_horizon(monkeypatch):
    from traider.research import graph as G
    monkeypatch.setattr(research.trainer_module, "manifest_summary", lambda _: {"interval_min": 5})
    resolved, job = research.resolve_automatic(research.PreflightRequest(
        dataset="m", algorithms=["PPO"], auto_training=True))
    graph = G.FeatureGraph.from_dict(job["graph"])
    validation = G.validate_graph(graph)
    assert validation.ok, validation.errors
    assert set(validation.feature_ids) == set(resolved.feature_ids)
    assert next(n for n in graph.nodes if n.kind == "Label").params["horizon_bars"] == 72


def test_auto_job_validates_before_queueing(client, monkeypatch):
    from traider.research.preflight import DatasetFacts
    monkeypatch.setattr(research.trainer_module, "manifest_summary", lambda _: {"interval_min": 5})
    monkeypatch.setattr(research, "_dataset_facts", lambda *a, **k: DatasetFacts(manifest_id="m", interval_min=5))
    data = {"dataset":"m","algorithms":["PPO"],"auto_training":True,"budget":"quick","device":"cpu"}
    response = client.post("/api/v1/research/preflight", json=data)
    assert response.status_code == 200 and not response.json()["ready"]
    assert response.json()["automatic"]["params"]["architecture"] == "hierarchical"
    response = client.post("/api/v1/jobs", json={"kind":"rl_train","request":data})
    assert response.status_code == 422


def test_aggressive_ranker_can_act_without_train_edge_gate(monkeypatch):
    monkeypatch.setattr(research.trainer_module, "manifest_summary", lambda _: {"interval_min": 60})
    resolved, job = research.resolve_automatic(research.PreflightRequest(
        dataset="m", algorithms=["Ridge"], auto_training=True, risk_profile="aggressive"))
    assert resolved.active_research and job["active_research"]
    assert job["max_position_weight"] == 0.35
    from traider.research import trainer
    config = trainer.config_from_request(job)
    assert config.rebalance_bars == 3 and config.min_weight_band == 0.03
