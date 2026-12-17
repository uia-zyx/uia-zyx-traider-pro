from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from traider.screener.speculative import risk_weights, screen


@pytest.fixture
def audit(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "scripts"))
    import annual_moex

    return annual_moex


def bars():
    h = np.tile([100.0, 105.0, 95.0, 100.0, 1000.0], (21, 8, 1))
    h[::2, :, 3] = 103.0
    return h


def test_screen_rank_and_missing():
    h = bars()
    h[-1, 7, 4] *= 10
    h[-4, 0, 3] = np.nan
    h[:, 1, 3] = 100.0
    ids, x = screen(h)
    assert ids.tolist() == [7, 2, 3, 4, 5, 6]
    assert x[0, 6] == pytest.approx(np.log(10))
    assert screen(np.zeros_like(h))[0].size == 0
    with pytest.raises(ValueError):
        screen(h[:-1])


def test_sizing():
    w = risk_weights([1.0] * 6 + [0.0], np.full(6, 0.01))
    assert w.sum() == pytest.approx(0.6)
    assert w.max() <= 0.12
    assert risk_weights([1.0, 1.0, 0.0], [0.02, 0.08])[1] < 0.04
    assert not risk_weights([1.0, 1.0], [0.01]).any()
    with pytest.raises(ValueError):
        risk_weights([np.nan, 0.0], [0.01])


def test_past_only(audit):
    p = np.full((64, 2), 100.0)
    x = audit.features(p, p)
    p[61:] = 150.0
    np.testing.assert_array_equal(audit.features(p, p)[0], x[0])
    returns = np.ones(42) * 0.001
    returns[40] = -1
    assert audit.gate(returns, np.ones(42)).nonzero()[0].tolist() == [40]
    assert not audit.gate(returns, np.zeros(42)).any()


def test_round_trip_missing_nonparticipant(audit):
    cfg = replace(audit.CFG, n_instruments=2, instrument_ids=("A", "B"), lots=(1, 1))
    p = np.array([[100.0, np.nan]])
    r = audit.replay(cfg, np.array([[0.10, 0.0]]), p, p, ["2026-03-02"])
    assert r["fills"] == 2
    assert r["final_rub"] == pytest.approx(999930, abs=0.15)
    assert r["months_above_20"] == 0 and not r["year_above_200"]
    with pytest.raises(ValueError, match="risk limit"):
        audit.replay(cfg, np.array([[0.13, 0.0]]), p, p, ["2026-03-02"])
