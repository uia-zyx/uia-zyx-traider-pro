from pathlib import Path

import numpy as np
import pytest

from traider.research.overlays import aggregate


def test_disagreement_discount():
    p = np.array([[1.0, 10.0], [2.0, 10.0], [3.0, 10.0], [4.0, 10.0], [5.0, 10.0]])
    np.testing.assert_allclose(aggregate(p, "CatBoostMean"), [3.0, 10.0])
    np.testing.assert_allclose(aggregate(p, "CatBoostConsensus"), [3.0 - np.sqrt(2.0), 10.0])
    with pytest.raises(ValueError):
        aggregate(p[:1], "CatBoostMean")


def test_ensemble_future_candles_do_not_change_entry():
    pytest.importorskip("catboost")
    from traider.research.net_exit import net_sessions

    rng = np.random.default_rng(42)
    a = np.tile([100.0, 102.0, 99.9, 100.0, 100.0], (5, 8, 2, 1))
    a[:, :, :, 3] += rng.uniform(0, 1, size=(5, 8, 2))
    a[0, 4, 0, 2] = 95.0
    original = net_sessions(a, 4, 3, 0.01, strategy="CatBoostMean")
    a[-1, 4:, :, 1:3] = [120.0, 75.0]
    changed = net_sessions(a, 4, 3, 0.01, strategy="CatBoostMean")
    np.testing.assert_array_equal(original[0][1][:4], changed[0][1][:4])


def test_session_duration_and_cash():
    torch = pytest.importorskip("torch")
    from traider.research.session_policy import values

    probs = torch.tensor([[[0.0, 1.0], [1.0, 0.0], [1.0, 0.0]]])
    payoff = torch.tensor([[[2.0, 0.0], [5.0, 0.0], [1.0, 0.0]]])
    duration = torch.tensor([[[2, 1], [1, 1], [1, 1]]])
    q, v = values(probs, payoff, duration)
    assert q[0, 0].tolist() == [3.0, 6.0]
    assert v.tolist() == [[6.0, 6.0, 1.0]]


def test_training_and_masked_actions():
    torch = pytest.importorskip("torch")
    from traider.research.session_policy import predict, session_inputs, train

    torch.set_num_threads(1)
    valid = torch.ones((4, 6, 2), dtype=torch.bool)
    valid[0] = False
    x = session_inputs(torch.randn(4, 6, 2, 32, 8), valid)
    reward = torch.zeros(4, 6, 7)
    duration = torch.ones_like(reward, dtype=torch.long)
    for mode in ("ppo", "net"):
        _, model = next(train(x, valid, reward, duration, mode, 17, epochs=1))
        scores = predict(model, x, valid, mode)
        assert torch.isfinite(scores).all()
        assert (scores[0].argmax(-1) == 6).all()


def test_no_overlapping_executions(monkeypatch):
    pytest.importorskip("torch")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "scripts"))
    from session_moex import evaluate, outcomes

    tape = np.tile([100.0, 100.0, 100.0, 100.0, 100.0], (1, 8, 1, 1))
    actions = np.ones((1, 6), int)
    r = evaluate(actions, outcomes(tape), [1], ["A"], ["2026-03-02"])
    assert [t[1] for t in r["ledger"]] == [12, 15]
    assert r["hit"] == 0 and r["pct"] < 0
    actions.fill(3)
    r = evaluate(actions, outcomes(tape), [1], ["A"], ["2026-03-02"])
    assert r["trades"] == 0 and r["hit"] is None
