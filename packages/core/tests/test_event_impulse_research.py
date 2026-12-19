import sys
from pathlib import Path
import numpy as np
from datetime import datetime,timedelta
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/"scripts"))
from event_impulse_research import signals
from research_cycle import Archive

def test_future_bars_cannot_change_past_signal():
    n,m=100,6
    base=np.arange(n)[:,None]*.2+100+np.arange(m)[None,:]
    bars=np.stack((base,base+1,base-1,base+.5,np.full((n,m),100000.)),axis=2)
    a=Archive([datetime(2026,1,1)+timedelta(hours=i) for i in range(n)],list("ABCDEF"),np.ones(m,int),bars,{})
    before,valid=signals(a)
    a.bars[95:]*=5
    after,valid2=signals(a)
    for k in before:np.testing.assert_equal(before[k][:95],after[k][:95])
    np.testing.assert_equal(valid[:95],valid2[:95])

def test_probability_model_never_fits_holdout_labels():
    from barrier_probability_research import expected_scores
    rng=np.random.default_rng(42)
    x=rng.normal(size=(100,6,3))
    y=rng.normal(0,.01,size=(100,6))
    valid=np.ones(y.shape,bool)
    train=np.arange(len(y))<75
    before=expected_scores(x,y,valid,train)
    y[~train]*=-10
    after=expected_scores(x,y,valid,train)
    assert np.isfinite(before).all()
    np.testing.assert_array_equal(before,after)
