"""Regression cases for release 26ca27a13848. No network or broker credentials."""
from types import SimpleNamespace
import numpy as np
import pytest
import polars as pl
from traider.research import backtest as bt, rl, rl_trainer as rt, trainer as tr, edge, baselines
from traider.research.trading_rules import TradingRules, session_of
from traider.research.protocol import STRESS_SCENARIOS


def test_ties_and_caps():
    assert baselines.rank_scores(np.array([1.,1.,2.])).tolist()==[.25,.25,1.]
    a=bt.project_risk(np.array([[.9,.8,.7]]),max_positions=1)
    assert np.argmax(a)==0


def test_msk():
    assert session_of(['2026-04-04T20:59:00Z','2026-04-04T21:00:00Z',
                       '2026-04-05T00:01:00+03:00']).tolist()==[0,1,1]


def test_frozen_calibration():
    n=24*10
    days=np.arange(n)//10
    steps=np.repeat(np.arange(n),5)
    columns=np.tile(np.arange(5),n)
    price=100*np.exp(np.outer(np.arange(n)%10,np.arange(5)*.003))
    def run(q,cost=7):
        return edge.estimate(columns,steps,columns,q,np.ones_like(price,bool),days,
                             np.arange(21*10*5),2,cost,1)
    a,info=run(price)
    assert info['status']=='active' and a[-1]>0 and a[-5]==0
    q=price.copy()
    q[210:]=1.
    assert run(q)[1]==info
    assert run(price,1000)[0].sum()==0
    assert run(price[:,::-1])[0].sum()==0


def test_scaler_matches_selected_fold():
    panel=SimpleNamespace(step_index=np.array([0,2]),step_instrument=np.array([0,0]))
    x=np.array([1.,0.,9.]).reshape(3,1,1)
    a=rt.apply_policy_scaler(panel,x,dict(mean=[3],scale=[2]))
    assert a.ravel().tolist()==[-1.,0.,3.]


def test_no_phantom_orders():
    x=np.array([100.,100.,110.,120.,125.])[:,None]
    def run(vol):
        return bt.simulate_portfolio({},np.full_like(x,.2),prices=x,available=x>0,
            decision_mask=np.ones(len(x),bool),instrument_ids=['A'],rules=TradingRules(),
            sessions=np.zeros(len(x)),volumes=np.full_like(x,vol))
    assert run(1e7).metrics['trade_count']==1
    assert run(0).metrics['trade_count']==0
    assert run(np.nan).metrics['trade_count']==0


def test_delay_and_passive_boundary():
    c=tr.TrainerConfig(dataset='test',algorithms=['Ridge'])
    slower=next(x for x in STRESS_SCENARIOS if x.added_latency_bars==1)
    assert tr.cost_model(tr._stressed_config(c,slower)).latency_steps==2
    p=np.array([100,100,110,110,990],float)[:,None]
    panel=SimpleNamespace(prices=p,available=p>0,steps=list(range(5)),instrument_ids=['A'],lots=[1])
    out=tr.simulate(panel,np.ones_like(p)*.4,config=c,step_mask=np.array([1,0,0,0,0]),passive_end=3)
    assert len(out.equity)==4 and 0<out.metrics['net_pnl_pct']<.1


def env(volume=1e7):
    price=np.linspace(100,110,21)[:,None]
    return rl.build_env(features=price[:,:,None]/100,prices=price,available=price>0,
        tradable=price>0,volumes=np.full_like(price,volume),
        config=rl.EnvConfig(n_instruments=1,n_features=1),rules=TradingRules(rebalance_bars=4))


def test_rl_decision_rewards_and_liquidity():
    a=rl.DecisionEnv(env())
    a.reset()
    _,r,_,_,info=a.step(np.array([.15,0.]))
    assert info['bars']==4 and r==pytest.approx(info['raw_reward']*100)
    assert a.base.metrics()['trade_count']==1
    b=rl.DecisionEnv(env(0))
    b.reset()
    b.step(np.array([.15,0.]))
    assert not b.base.history()


@pytest.mark.parametrize('name',['PPO','SAC','TD3'])
def test_policy_update(name):
    pytest.importorskip('stable_baselines3')
    kw={'n_steps':32,'batch_size':16} if name=='PPO' else {'learning_starts':8,'batch_size':16,'buffer_size':256}
    a=rl.PolicyAdapter(name,params=kw).fit(env(),total_timesteps=64,seed=12)
    assert a.diagnostics['actual_decision_steps']>=64
    assert a.model._n_updates>0
    assert np.isfinite(a.predict(env().reset()[0])).all()


def test_real_lookback():
    p=np.array([100,108,116,111.])[:,None]
    assert edge.price_rule(p,'Momentum',1)[-1,0]<0
    assert edge.price_rule(p,'Momentum',3)[-1,0]>0
    p[-1]=95
    assert edge.price_rule(p,'MeanReversion',3,1)[-1,0]>0
    assert edge.price_rule(p,'MeanReversion',3,3)[-1,0]==0


@pytest.mark.parametrize('name',['Ridge','Momentum','MeanReversion','LightGBM','CatBoost'])
def test_all_rankers(name):
    if name in ('LightGBM','CatBoost'):
        pytest.importorskip(name.lower())
    from datetime import UTC,datetime,timedelta
    from traider.research import splits
    rng=np.random.default_rng(42)
    n=180*12
    t=[datetime(2024,1,1,8,tzinfo=UTC)+timedelta(days=i//12,minutes=5*(i%12)) for i in range(n)]
    x=rng.normal(size=(n*5,2))
    panel=SimpleNamespace(matrix=x,feature_ids=['ret_1','bb_z_20'],
        step_index=np.repeat(np.arange(n),5),step_instrument=np.tile(np.arange(5),n),
        prices=100*np.exp(np.cumsum(x[:,0].reshape(n,5)*.003,axis=0)),
        tradable=np.ones((n,5),bool),available=np.ones((n,5),bool),
        steps=t,labels=rng.normal(size=n*5)*.01,
        instrument_ids=list('ABCDE'),lots=[1]*5,
        frame=pl.DataFrame(dict(label_available_at=[v+timedelta(minutes=10) for v in t for _ in range(5)],
                                volume=[100000]*(n*5))))
    rows=np.arange(n*5)
    fold=splits.Fold(0,rows[:10200],rows[10200:])
    c=tr.TrainerConfig(dataset='test',algorithms=[name],horizon_bars=2)
    result=tr.run_fold(name,panel=panel,fold=fold,config=c,dataset_hash='',graph_hash='',
                       params={'iterations':5} if name=='CatBoost' else {'n_estimators':5} if name=='LightGBM' else {'entry_z':.5} if name=='MeanReversion' else {})
    assert result.n_train<10200 and result.n_validation==600
    assert result.metrics['diagnostics']['edge_filter']['status'] in ('blocked','active')


def test_sparse_evidence_stays_in_cash():
    score=np.arange(100,dtype=float)
    a,report=edge.estimate(score,np.arange(100)//5,np.arange(100)%5,np.ones((20,5)),
        np.ones((20,5),bool),np.arange(20)//10,np.arange(100),2,7,1)
    assert report['status']=='insufficient' and np.all(a==0)


def test_same_passive_reference_in_both_paths():
    n=21
    price=np.column_stack([np.linspace(123,130,n),np.linspace(350,295,n)])
    panel=SimpleNamespace(prices=price,available=price>0,tradable=price>0,steps=list(range(n)),
        instrument_ids=['A','B'],lots=[10,100],feature_ids=[],matrix=np.ones((n*2,1)))
    steps=np.arange(3,18)
    rc=rt.RLConfig(dataset='test',algorithm='PPO')
    sc=tr.TrainerConfig(dataset='test',algorithms=['Ridge'],commission_bps=rc.commission_bps,
        slippage_bps=rc.slippage_bps,initial_cash=rc.initial_cash,max_participation=rc.max_participation)
    w=rt.window_of(panel,np.ones((n,2,1)),None,steps)
    baseline=rt._benchmarks(w,config=rc,decision_steps=steps)['equal_buy_hold']
    mask=np.zeros(n,bool)
    mask[steps[0]]=True
    actual=tr.simulate(panel,np.full_like(price,.5),config=sc,step_mask=mask,passive_end=steps[-1])
    for key in ['net_pnl','trade_count','turnover']:
        assert actual.metrics[key]==baseline[key]
