import json
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from traider.datastore import BarStore
from traider.research import audit, trainer
from traider.research.backtest import simulate_portfolio
from traider.research.optimal_exit import replay
from traider.research.rl import adjusted_rate


def test_trace(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    ctx = SimpleNamespace(kind="train_experiment", job_id="test")
    x = np.arange(310).reshape(-1, 1) % 2
    with audit.trace(ctx):
        audit.record("sample", api_key="hidden", score=np.nan)
        simulate_portfolio(
            {},
            x,
            prices=np.full_like(x, 100),
            available=np.ones_like(x),
            decision_mask=np.ones(len(x)),
            instrument_ids=["SBER"],
        )
    rows = [json.loads(line) for line in audit.path_for("test").read_text().splitlines()]
    assert "api_key" not in rows[1] and rows[1]["score"] is None
    assert sum(r["event"] == "fill" for r in rows) > 200
    assert not audit.active()
    with pytest.raises(ValueError):
        audit.path_for("../bad")


def test_multi(monkeypatch):
    def train(ctx, config):
        (a,) = config.algorithms
        return dict(models=[a], cv={}, experiment_id=a, duration_seconds=1)

    monkeypatch.setattr(trainer, "_train_one", train)
    names = ["Ridge", "Momentum"]
    ctx = SimpleNamespace(request=dict(algorithms=names, dataset="demo"), check_cancelled=lambda: None)
    result = trainer.run_training(ctx)
    assert result["models"] == names
    assert len(result["comparison"]) == 2


def test_schedule():
    assert adjusted_rate(1, 1, 2, False) == 0.5
    assert adjusted_rate(1, 0.125, 4, False) == 0.125
    assert adjusted_rate(1, 0.5, 0, True) == 0.55


def test_tail(tmp_path):
    store = BarStore(tmp_path)
    for i in range(5):
        d = tmp_path / f"bars/interval=5/instrument_id=A/date=2026-01-0{i + 1}"
        d.mkdir(parents=True)
        pl.DataFrame({"ts": [2 * i, 2 * i + 1]}).write_parquet(d / "part.parquet")
    assert store.read_recent("A", 5, 3)["ts"].to_list() == [7, 8, 9]


def test_exit():
    q = np.array([0, 24, 2, -1, 0, 18]).reshape(1, 6, 1)
    r = replay(q, ["2026-01-01"], ["A"], [1], np.ones((1, 8, 1, 5)) * 100, 10)
    assert [i["action"] for i in r["events"]] == ["wait", "buy", "hold", "sell", "wait", "buy", "sell"]
    assert r["pct"] < 0 and r["trades"] == 2
