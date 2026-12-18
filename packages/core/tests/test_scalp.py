from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from traider.research.scalp import exit_price, signals, simulate
from traider.routers import data


def test_signal_prefix_and_stop_priority():
    a = np.tile([100.0, 102.0, 99.0, 101.0, 10.0], (8, 3, 1))
    a[2, 0] = [100, 104, 99, 104, 30]
    assert signals(a)[2, 0] == 5
    np.testing.assert_equal(signals(a)[:4], signals(a[:4]))
    assert exit_price([100, 110, 90, 105, 1], 100, 0.01, 0.02) == (98, "stop")
    assert exit_price([90, 110, 89, 105, 1], 100, 0.01, 0.02) == (90, "stop")


def test_cash_and_lots():
    a = np.tile([100.0, 100.0, 100.0, 100.0, 10.0], (4, 2, 1))
    s = np.zeros((4, 2))
    s[1] = [5, 3]
    full = simulate([(a, s)], [10, 10], 1, focus=True)
    split = simulate([(a, s)], [10, 10], 1)
    assert full["concentrated"] == 1 and full["trades"] == 1
    assert split["trades"] == 2 and split["concentrated"] == 0
    assert full["net"] == -full["costs"] and full["net"] < split["net"] < 0
    s[1] = 5
    assert simulate([(a, s)], [10, 10], 1, focus=True)["concentrated"] == 0


def test_intraday_route(monkeypatch):
    ts = datetime(2025, 2, 3, 7, tzinfo=UTC)
    bars = pl.DataFrame(
        [
            dict(
                ts=ts + timedelta(minutes=i * 5),
                available_at=ts + timedelta(minutes=5 * i + 6),
                open=100,
                high=102,
                low=99,
                close=102,
                volume=100,
            )
            for i in range(96)
        ]
    )
    monkeypatch.setattr(data, "_load_manifest", lambda key: {"instruments": '["a"]'})
    monkeypatch.setattr(data, "get_databases", lambda: SimpleNamespace(market=None))
    monkeypatch.setattr(data, "_instrument_catalog", lambda *args: {"a": {"lot_size": 10}})
    monkeypatch.setattr(data.BarStore, "read_bars", lambda *args, **kwargs: bars)
    result = data.intraday_report("m", ["a"], 5, 0.5, 0.4, 0.03, 0.02)
    assert result["rows"][0]["days"] == 1
    assert result["rows"][0]["trades"] > 0
    with pytest.raises(data.ValidationError):
        data.intraday_report("m", ["a", "a"], 5, 0.5, 0.4, 0.03, 0.02)


def test_active_research_shared_and_optional():
    from traider.research import rl_trainer, trainer
    from traider.research.baselines import SKLEARN_ALGORITHMS

    for algo in (
        "Ridge",
        "LightGBM",
        "CatBoost",
        "Momentum",
        "MeanReversion",
        *SKLEARN_ALGORITHMS,
        "PPO",
        "SAC",
        "TD3",
    ):
        parse = (
            rl_trainer.config_from_request if algo in ("PPO", "SAC", "TD3") else trainer.config_from_request
        )
        request = dict(dataset="local", algorithms=[algo], algorithm=algo, preset="technical")
        assert not parse(request).active_research
        cfg = parse(dict(request, active_research=True))
        assert cfg.active_research and cfg.rebalance_bars == 1
        assert cfg.min_hold_bars == cfg.min_weight_band == cfg.turnover_daily_cap == 0
    panel = SimpleNamespace(
        prices=np.ones((3, 2)),
        step_index=np.repeat(np.arange(3), 2),
        step_instrument=np.tile([0, 1], 3),
        tradable=np.array([[True, True], [True, True], [False, True]]),
    )
    scores, report = trainer.edge_filter(panel, np.array([-0.3, -0.2, 0.0, 0.0, 9.0, 0.1]), [], cfg)
    assert np.flatnonzero(scores).tolist() == [1, 5]
    assert report["status"] == "relative_rank"


def test_net_exit_causal_and_costs():
    pytest.importorskip("catboost")
    from traider.research.net_exit import context, net_sessions, outcomes

    day = np.tile([100.0, 100.1, 99.95, 100.0, 10.0], (8, 2, 1))
    day[3, 0] = [100.0, 101.0, 99.9, 100.5, 50.0]
    day[4, 1] = [100.0, 100.1, 99.0, 99.5, 50.0]
    other = day.copy()
    other[4:, :, :4] *= 2
    np.testing.assert_equal(context(day, 4), context(other, 4))
    assert outcomes(day, 2, 1, 0.005, 0.004, 0.0003, 0.0002)[0] < 0
    sessions = net_sessions([day, day, day], 2, 1, 0.005)
    assert len(sessions) == 1
    assert sessions[0][1].shape == (8, 2)
    with pytest.raises(ValueError, match="future"):
        net_sessions([day, day], 1, 1, 0.005, available=[[7] * 8, [7] * 8])
