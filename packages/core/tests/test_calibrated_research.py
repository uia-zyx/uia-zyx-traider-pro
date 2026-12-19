from datetime import datetime, timedelta
from pathlib import Path
import sys
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
try:
    from calibrated_barrier_research import calibrate
finally:
    sys.path.pop(0)


def test_calibration_ignores_future_outcome_and_rejects_out_of_support():
    scores = np.tile(np.linspace(-.01, .01, 20), (20, 1))
    scores[19, 0] = 9
    y = np.full(scores.shape, .02)
    valid = np.ones_like(y, dtype=bool)
    calibration = np.arange(20) < 15
    clock = [datetime(2025, 1, 1)+timedelta(days=i) for i in range(20)]
    first = calibrate(scores, y, valid, calibration, clock)
    y[~calibration] = -.99
    second = calibrate(scores, y, valid, calibration, clock)
    np.testing.assert_equal(first, second)
    assert np.isnan(first[-1, 0])
    assert np.isfinite(first[0, 0])


def test_insufficient_daily_coverage_abstains():
    scores = np.linspace(0, 1, 200).reshape(2, 100)
    valid = np.ones_like(scores, dtype=bool)
    assert np.isnan(calibrate(scores, scores, valid, np.ones(2, bool),
                              [datetime(2025, 1, 1)]*2)).all()
