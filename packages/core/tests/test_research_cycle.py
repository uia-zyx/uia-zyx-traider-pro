"""Regression tests for the standalone chronological research replay."""
import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

path = Path(__file__).resolve().parents[3] / "scripts" / "research_cycle.py"
spec = importlib.util.spec_from_file_location("research_cycle", path)
cycle = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = cycle
spec.loader.exec_module(cycle)


def archive():
    clock = [datetime(2026, 1, 5, 10, tzinfo=timezone.utc) + timedelta(hours=i) for i in range(8)]
    bars = np.tile([100., 110., 90., 100., 1000.], (8, 1, 1))
    return cycle.Archive(clock, ["X"], np.array([10]), bars, {})


def test_next_open_and_shared_volume_cap():
    a = archive()
    a.bars[1, 0, :4] = [100, 120, 99, 110]
    a.bars[2, 0, :4] = [110, 110, 90, 90]
    ent, ext = cycle.schedule(a, 1)
    scores = np.zeros((8, 1))
    scores[0] = 1
    result = cycle.replay(a, scores, np.ones_like(scores, bool), ent, ext, np.arange(8), 1, .01, capital=10000)
    # 90 shares at 100, 10 sold at 110 and 80 carried to next close at 90.
    assert result["trades"] == 3
    assert result["net"] < 0
    assert result["unclosed"] == 0
    assert result["exposure"] > 0
    assert np.isclose(result["fees"], 9000*cycle.BUY + (1100+7200)*cycle.SELL)


def test_missing_exit_carries_position():
    a = archive()
    a.bars[2] = np.nan
    a.bars[3, 0, :4] = [90, 100, 80, 85]
    ent, ext = cycle.schedule(a, 2)
    assert ext[0] == 2  # missing quote never changes scheduled eligibility
    scores = np.zeros((8, 1))
    scores[0] = 1
    result = cycle.replay(a, scores, np.ones_like(scores, bool), ent, ext, np.arange(8), 1, .01, capital=10000)
    assert result["trades"] == 2
    assert result["net"] < -.1
    assert result["unclosed"] == 0


def test_future_candle_cannot_change_observations():
    a = archive()
    a.clock = a.clock * 5
    a.bars = np.tile(a.bars, (5, 2, 1))
    a.symbols = ["X", "Y"]
    a.lots = np.array([10, 10])
    before, valid, _ = cycle.features(a)
    a.bars[30:] *= 2
    after, later_valid, _ = cycle.features(a)
    np.testing.assert_array_equal(before[:30], after[:30])
    np.testing.assert_array_equal(valid[:30], later_valid[:30])
