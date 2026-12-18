from datetime import UTC, datetime, timedelta

import polars as pl
import pytest

from traider.screener.activity import activity
from traider.screener.engine import _historical_universe


def test_activity_excludes_stale_and_zero_volume():
    tape = {t: [100, 102, 98, 101, 300] for t in range(21)}
    rank = activity(
        {"a": tape, "b": dict(list(tape.items())[:-1]), "c": {**tape, 20: [100, 102, 98, 101, 0]}}
    )
    assert rank["total"] == 3 and [r["instrument_id"] for r in rank["rows"]] == ["a"]


def test_historical_turnover():
    cutoff = datetime(2026, 1, 16, 12, tzinfo=UTC)

    class Store:
        def read_bars(self, key, interval, **kwargs):
            assert kwargs["cutoff"]
            return pl.DataFrame(
                {"ts": [cutoff - timedelta(hours=1), cutoff], "value": [12, 30] if key == "a" else [5, 8000]}
            )

    items = [dict(instrument_id=i) for i in ["b", "a"]]
    assert _historical_universe(items, Store(), cutoff, 60)[0]["instrument_id"] == "a"


def test_actor_mask_permutation_and_prefix():
    torch = pytest.importorskip("torch")
    from traider.research.memory_policy import WindowActor

    torch.set_num_threads(1)
    model = WindowActor().eval()
    x = torch.randn(2, 3, 32, 8)
    mask = torch.tensor([[True, False, True], [False, False, False]])
    with torch.no_grad():
        logits, _ = model(x, mask)
        swapped, _ = model(x.flip(1), mask.flip(1))
        torch.testing.assert_close(swapped[:, :9].reshape(2, 3, 3), logits[:, :9].reshape(2, 3, 3).flip(1))
        assert logits[1].argmax().item() == 9
        x[:, 1] = float("nan")
        torch.testing.assert_close(model(x, mask)[0], logits)


def test_activity_manifest_end_is_last_open(monkeypatch):
    from types import SimpleNamespace

    from traider.routers import data

    t = datetime(2026, 1, 1, tzinfo=UTC)
    bars = pl.DataFrame(
        [
            dict(
                ts=t + timedelta(hours=i),
                open=100.0,
                high=103.0,
                low=98.0,
                close=100.0 + (i == 20),
                volume=50.0,
            )
            for i in range(25)
        ]
    )
    manifest = dict(
        interval_min=60,
        instruments='["i"]',
        start_at=t.isoformat(),
        end_at=(t + timedelta(hours=20)).isoformat(),
    )
    monkeypatch.setattr(data, "_load_manifest", lambda _: manifest)
    monkeypatch.setattr(data, "_instrument_catalog", lambda *_: {"i": {"secid": "A"}})
    monkeypatch.setattr(data, "get_databases", lambda: SimpleNamespace(market=None))
    monkeypatch.setattr(data, "BarStore", lambda *_: SimpleNamespace(read_bars=lambda *args, **kwargs: bars))
    row = data.dataset_activity("m")["rows"][0]
    assert row["ticker"] == "A" and row["change"] == pytest.approx(1.0)


def test_memory_inputs_do_not_use_current_or_future_high_low(monkeypatch):
    from pathlib import Path

    import numpy as np

    pytest.importorskip("torch")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "scripts"))
    from memory_moex import inputs

    a = np.tile([100.0, 102.0, 99.0, 101.0, 50.0], (6, 8, 2, 1))
    first = inputs(a)[0][0]
    a[4, 2:, :, 1:3] = [180.0, 20.0]
    np.testing.assert_array_equal(first, inputs(a)[0][0])
    assert not np.array_equal(first, inputs(a, 3)[0][0])


def test_activity_prefers_liquidity_at_equal_motion():
    tape = {t: [100., 102., 99., 100.+t/100, 100.] for t in range(21)}
    liquid = {t: [*bar[:4], bar[4]*10] for t,bar in tape.items()}
    ranked = activity({"thin": tape, "liquid": liquid})["rows"]
    assert ranked[0]["instrument_id"] == "liquid"
    assert ranked[0]["turnover_proxy"] > ranked[1]["turnover_proxy"]
