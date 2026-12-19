"""Intrabar stop execution regression tests; OHLC never implies perfect path."""
import importlib.util
import sys
from pathlib import Path

import numpy as np

scripts=Path(__file__).resolve().parents[3]/"scripts"
sys.path.insert(0,str(scripts))
try:
    spec=importlib.util.spec_from_file_location("barrier_research",scripts/"barrier_research.py")
    barrier=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(barrier)
finally:
    sys.path.remove(str(scripts))


def test_ambiguous_bar_assumes_stop_first():
    price,why=barrier.exit_quote(np.array([100.,110.,90.,101.,1000.]),100,.01,.02)
    assert price==99
    assert why=="stop"


def test_stop_gap_fills_at_worse_open():
    price,why=barrier.exit_quote(np.array([95.,103.,94.,100.,1000.]),100,.01,.02)
    assert price==95
    assert why=="stop_gap"


def test_target_gap_is_not_price_improvement():
    price,why=barrier.exit_quote(np.array([105.,110.,104.,107.,1000.]),100,.01,.02)
    assert price==102
    assert why=="target_gap"


def test_missing_candle_never_invents_fill():
    assert barrier.exit_quote(np.full(5,np.nan),100,.01,.02,True) is None
