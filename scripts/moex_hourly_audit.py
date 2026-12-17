"""Reproduce the fixed hourly diagnostic. See docs/moex-hourly-audit.md."""
import argparse
import csv
import hashlib
import json
from datetime import datetime
from pathlib import Path

import numpy as np
from traider.research import rl, trainer as tr, backtest as bt
from traider.research.trading_rules import TradingRules

NAMES = 'SBER GAZP LKOH ROSN NVTK TATN MGNT PLZL CHMF ALRS MOEX VTBR YDEX GMKN AFLT NLMK'.split()
SEED = 17
RULES = TradingRules(rebalance_bars=4, min_hold_bars=4, min_weight_band=.025, turnover_daily_cap=1.)
CFG = rl.EnvConfig(n_instruments=16, n_features=7, initial_cash=1_000_000., max_participation=0.,
                   commission_bps=0., commission_sell_bps=3., slippage_bps=2., slippage_sell_bps=2.,
                   max_gross_exposure=.7, max_position_weight=.12, max_positions=8,
                   seed=SEED, instrument_ids=tuple(NAMES))


def load(root):
    hashes = {}
    def read(name):
        raw = (root / (name+'.csv')).read_bytes()
        hashes[name] = hashlib.sha256(raw).hexdigest()
        return csv.DictReader(raw.decode('utf-8-sig').splitlines())
    lots = {r['ticker']:int(r['lot_size']) for r in read('instruments')}
    tables = []
    for name in NAMES:
        table = {}
        for r in read(name):
            ts = datetime.fromisoformat(r['datetime_msk'])
            if r['session'] != 'REGULAR' or not '2025-08' <= r['datetime_msk'][:7] < '2026-09' or not 10 <= ts.hour <= 17:
                continue
            if ts in table:
                raise ValueError('duplicate')
            table[ts] = float(r['close'])
        tables.append(table)
    times = sorted(tables[0])
    if not all(sorted(t)==times for t in tables) or not times:
        raise ValueError('unaligned')
    for i in range(0,len(times),8):
        if [t.hour for t in times[i:i+8]] != list(range(10,18)) or times[i].date()!=times[i+7].date():
            raise ValueError('incomplete')
    price = np.array([[t[d] for t in tables] for d in times])
    if not (np.isfinite(price) & (price>0)).all():
        raise ValueError('bad price')
    return times,price,[lots[n] for n in NAMES],hashes


def features(p):
    moves = np.diff(np.log(p),axis=0,prepend=np.log(p[:1]))
    def lag(n):
        return np.log(p/p[np.maximum(0,np.arange(len(p))-n)])
    past = np.lib.stride_tricks.sliding_window_view(np.pad(p,((19,0),(0,0)),mode='edge'),20,axis=0)
    vol = np.lib.stride_tricks.sliding_window_view(np.pad(moves,((19,0),(0,0))),20,axis=0).std(-1)
    return np.stack([moves,lag(4),lag(8),lag(24),lag(8)-np.median(lag(8),axis=1,keepdims=True),
                     vol,(p-past.mean(-1))/np.maximum(past.std(-1),1e-8)],axis=2)


class Intraday(rl.PortfolioEnv):
    def action_to_targets(self,action):
        if self._step%8==5:
            return np.zeros(self.n_instruments)
        return super().action_to_targets(action)


def environment(cfg,x,p):
    t = np.arange(len(p))
    return Intraday(features=x,prices=p,available=p>0,tradable=p>0,config=cfg,
                    decision_mask=np.isin(t%8,[0,5]),sessions=t//8,rules=RULES)


def main():
    from dataclasses import replace
    import torch
    torch.set_num_threads(1)
    ap=argparse.ArgumentParser()
    ap.add_argument('folder',type=Path)
    ap.add_argument('model',choices=['PPO','SAC','TD3','rank'])
    args=ap.parse_args()
    times,p,lots,hashes=load(args.folder)
    cfg=replace(CFG,lots=tuple(lots))
    cut=next(i for i,t in enumerate(times) if t.year==2026 and t.month==3)
    x=features(p)
    train=x[24:cut]
    z=np.clip((x-train.mean((0,1)))/np.maximum(train.std((0,1)),1e-8),-6,6)
    result={'hashes':hashes,'train_days':(cut-24)//8,'test_days':(len(p)-cut)//8,
            'first_bar':times[cut].isoformat(),'last_bar':times[-1].isoformat(),'models':{}}
    def record(name,m,**extra):
        result['models'][name]={**{k:m[k] for k in ('net_pnl','net_pnl_pct','trade_count','turnover',
            'max_drawdown','fees_paid','commission_paid','slippage_paid')},**extra}
    if args.model!='rank':
        agent=rl.PolicyAdapter(args.model)
        agent.fit(environment(cfg,z[24:cut],p[24:cut]),total_timesteps=4096,seed=SEED)
        test=environment(cfg,z[cut:],p[cut:])
        metrics=rl.evaluate_policy(agent,test,seed=SEED)
        assert not any(test._state.positions.values())
        record(args.model,metrics,updates=int(agent.model._n_updates))
    else:
        rankers(result,record,p,x,cfg,cut,times)
    print(json.dumps(result,ensure_ascii=False,allow_nan=False,indent=2))


def rankers(result,record,p,x,cfg,cut,times):
    import polars as pl
    from traider.research import edge
    n,m=p.shape
    # Fixed schedule. Signal at 11:00 MSK, fill 12:00, liquidation 16:00 -> 17:00.
    t=np.arange(24,cut,8)
    target=np.zeros_like(p)
    target[t]=p[t+6]/p[t+1]-1
    split=cut-8*max(20,len(t)//5)
    scale=x[24:split]
    z=np.clip((x-scale.mean((0,1)))/np.maximum(scale.std((0,1)),1e-8),-6,6)
    panel=tr.Panel(pl.DataFrame(),['ret_1','ret_4','ret_8','ret_24','relative','vol_20','bb_z_20'],
        NAMES,p,list(cfg.lots),times,x.reshape(-1,7),target.ravel(),np.repeat(np.arange(n),m),
        np.tile(np.arange(m),n),p>0,p>0)
    train=np.flatnonzero((panel.step_index>=24)&(panel.step_index<split)&(panel.step_index%8==0))
    calibration=np.arange(split*m,cut*m)
    result['calibration_days']=(cut-split)//8
    test=p[cut:]
    pos=np.arange(len(test))
    def run(name,w,passive=False,**extra):
        mask=(pos==0) if passive else np.isin(pos%8,[0,5])
        if not passive:
            w[pos%8!=0]=0
        out=bt.simulate_portfolio({},w,prices=test,available=test>0,decision_mask=mask,
            instrument_ids=NAMES,lots=cfg.lots,costs=cfg.cost_model,
            rules=None if passive else RULES,sessions=pos//8)
        record(name,out.metrics,**extra)
    run('cash',np.zeros_like(test))
    run('equal_buy_hold',np.full_like(test,1/m),True)
    run('equal_intraday',np.full_like(test,.7/m))
    for name in ['Ridge','LightGBM','CatBoost','Momentum','MeanReversion']:
        matrix=z.reshape(-1,7)
        model,_=tr.fit_model(name,panel=panel,train_indices=train,seed=SEED,
                            matrix=matrix if tr._uses_scaled_matrix(name) else None)
        scores=tr.predict_panel(name,model,panel,matrix)
        filtered,evidence=edge.estimate(scores,panel.step_index,panel.step_instrument,p,p>0,
            np.arange(n)//8,calibration,5,cfg.cost_model.round_trip_cost*10000,1)
        if name in ('Momentum','MeanReversion'):
            filtered[scores<=0]=0
        weights=tr.scores_to_weights(panel,filtered,top_k=8,limits={'max_position_weight':.12,
            'max_gross_exposure':.7,'max_positions':8})
        raw=tr.scores_to_weights(panel,scores,top_k=8,limits={'max_position_weight':.12,
            'max_gross_exposure':.7,'max_positions':8})
        run(name+'_unfiltered',raw[cut:])
        run(name,weights[cut:],filter_status=evidence['status'],bins=evidence['accepted'])


if __name__=='__main__':
    main()
