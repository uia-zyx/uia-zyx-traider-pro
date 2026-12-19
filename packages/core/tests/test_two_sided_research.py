"""Accounting and scheduling for hypothetical short diagnostics."""
import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

scripts=Path(__file__).resolve().parents[3]/"scripts"
sys.path.insert(0,str(scripts))
try:
    spec=importlib.util.spec_from_file_location("two_sided_research",scripts/"two_sided_research.py")
    both=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(both)
finally:
    sys.path.remove(str(scripts))


def test_short_sale_proceeds_are_not_reinvested_and_pnl_reconciles():
    t=datetime(2026,1,1,tzinfo=timezone.utc)
    a=both.Archive(
        [t+timedelta(days=i) for i in range(3)],["X"],np.array([1]),
        np.array([[[100.,100.,100.,100.,10000.]],[[100.,100.,90.,90.,10000.]],[[90.,90.,90.,90.,10000.]]]),{})
    scores=np.array([[-1.],[0.],[0.]])
    valid=np.ones((3,1),bool)
    ent,ext=both.schedule_days(3,1)
    result=both.replay(a,scores,valid,ent,ext,np.arange(3),1,.01,borrow_rate=0,capital=10000)
    # 99 shares shorted at 100 and covered at 90; no proceeds reused.
    expected=99*10-99*100*both.SELL-99*90*both.BUY
    assert np.isclose(result["net"],expected/10000)
    assert np.isclose(sum(result["symbol_net"].values()),expected)
    assert result["short_entries"]==1
    assert result["unclosed"]==0


def test_short_borrow_entry_does_not_charge_prior_weekend():
    t=datetime(2026,1,2,tzinfo=timezone.utc)
    a=both.Archive(
        [t,t+timedelta(days=3),t+timedelta(days=4)],["X"],np.array([1]),
        np.tile([100.,100.,100.,100.,10000.],(3,1,1)),{})
    ent,ext=both.schedule_days(3,1)
    result=both.replay(a,np.array([[-1.],[0.],[0.]]),np.ones((3,1),bool),ent,ext,np.arange(3),1,.01,borrow_rate=.365,capital=10000)
    assert np.isclose(result["borrow"],9.9)
