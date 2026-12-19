"""Causality checks for daily and morning feature alignment."""
import csv
import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

scripts = Path(__file__).resolve().parents[3] / "scripts"
sys.path.insert(0, str(scripts))
try:
    spec = importlib.util.spec_from_file_location("regime_research", scripts / "regime_research.py")
    regime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(regime)
finally:
    sys.path.remove(str(scripts))


def make_daily(path, shock_day=None):
    base = datetime(2026,1,1,tzinfo=timezone.utc)
    with path.open("w") as f:
        writer=csv.writer(f)
        writer.writerow(["datetime_msk","session","open","high","low","close","volume"])
        for i in range(40):
            price=100+i+(1000 if i==shock_day else 0)
            writer.writerow([(base+timedelta(days=i)).isoformat(),"REGULAR",price,price+2,price-2,price+1,10000])


def make_archive():
    clock=[datetime(2026,1,24,6,tzinfo=timezone.utc)+timedelta(days=d,hours=h)
           for d in range(4) for h in range(12)]
    bars=np.tile([100.,110.,90.,102.,1000.],(len(clock),1,1))
    return regime.Archive(clock,["X"],np.array([10]),bars,{})


def test_same_day_daily_bar_is_never_visible(tmp_path):
    a=make_archive()
    make_daily(tmp_path/"X.csv")
    f,p,_=regime.daily_context(tmp_path,a)
    make_daily(tmp_path/"X.csv",shock_day=24)
    g,q,_=regime.daily_context(tmp_path,a)
    # Jan 25's daily candle changes Jan 26 onwards, never Jan 25 itself.
    np.testing.assert_array_equal(f[:24],g[:24])
    np.testing.assert_array_equal(p[:24],q[:24])
    assert np.any(f[24:]!=g[24:])


def test_later_intraday_high_cannot_change_earlier_observation(tmp_path):
    a=make_archive()
    make_daily(tmp_path/"X.csv")
    first,valid,_=regime.extended_features(a,tmp_path)
    a.bars[40:,0,1]*=10
    second,valid2,_=regime.extended_features(a,tmp_path)
    np.testing.assert_array_equal(first[:40],second[:40])
    np.testing.assert_array_equal(valid[:40],valid2[:40])
