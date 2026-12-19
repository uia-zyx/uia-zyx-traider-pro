"""Chronological research loop for hourly MOEX archive; experiments only.

Fit on past months, tune on the immediately following validation month, then
freeze the recipe for the next month. No model uses a future candle as input.
Archive was previously inspected; results are historical diagnostics, not
independent live performance. Long-only, next-open entry, timed close exit.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
import warnings

import numpy as np
from scipy.stats import rankdata
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.neural_network import MLPRegressor
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

BUY = .0002
SELL = .0005
CAP = .1
TARGET = .10


@dataclass
class Archive:
    clock: list
    symbols: list
    lots: np.ndarray
    bars: np.ndarray
    hashes: dict


def load(root):
    with (root / "instruments.csv").open(encoding="utf-8-sig") as f:
        lots = {r["ticker"]: int(r["lot_size"]) for r in csv.DictReader(f)}
    symbols = sorted(lots)
    maps, hashes = [], {}
    for symbol in symbols:
        path = root / (symbol + ".csv")
        raw = path.read_bytes()
        hashes[symbol] = hashlib.sha256(raw).hexdigest()
        rows = {}
        for r in csv.DictReader(raw.decode("utf-8-sig").splitlines()):
            t = datetime.fromisoformat(r["datetime_msk"])
            if r["session"] != "REGULAR" or not 10 <= t.hour < 18:
                continue
            values = np.array([float(r[k]) for k in ("open", "high", "low", "close", "volume")])
            if not np.isfinite(values).all() or min(values) <= 0 or values[2] > min(values[[0,3]]) or values[1] < max(values[[0,3]]):
                continue
            if t in rows:
                raise ValueError(f"duplicate candle {symbol} {t}")
            rows[t] = values
        maps.append(rows)
    observed = sorted(set().union(*(set(m) for m in maps)))
    # Include missing whole-market hours on observed trading days.
    days = {t.replace(hour=0, minute=0, second=0, microsecond=0) for t in observed}
    clock = sorted(d + timedelta(hours=h) for d in days for h in range(10, 18))
    bars = np.full((len(clock),len(symbols),5), np.nan)
    positions = {t:i for i,t in enumerate(clock)}
    for j, rows in enumerate(maps):
        for t, values in rows.items():
            bars[positions[t], j] = values
    return Archive(clock, symbols, np.array([lots[s] for s in symbols]), bars, hashes)


def features(a):
    op, hi, lo, cl, vo = a.bars.transpose(2,0,1)
    n,m = cl.shape
    out=[]
    names=[]
    def add(name,x):
        names.append(name); out.append(x)
    with warnings.catch_warnings(), np.errstate(divide="ignore", invalid="ignore"):
        warnings.simplefilter("ignore",RuntimeWarning)
        for k in (1,2,3,6,12,24):
            r=np.full_like(cl,np.nan); r[k:]=cl[k:]/cl[:-k]-1
            add(f"ret_{k}",r)
        add("body",cl/op-1)
        add("range",(hi-lo)/op)
        add("location",(cl-lo)/np.maximum(hi-lo,1e-10)-.5)
        gap=np.full_like(cl,np.nan);gap[1:]=op[1:]/cl[:-1]-1
        add("gap",gap)
        volr=np.full_like(cl,np.nan)
        atr=np.full_like(cl,np.nan)
        for t in range(20,n):
            volr[t]=np.log(vo[t]/np.nanmedian(vo[t-20:t],axis=0))
            atr[t]=np.nanmean((hi[t-20:t]-lo[t-20:t])/cl[t-20:t],axis=0)
        add("vol_ratio",volr);add("atr",atr)
        add("hour",np.broadcast_to(np.array([t.hour for t in a.clock])[:,None]/24,(n,m)))
        # Cross-section at the completed decision candle, no future cell.
        for idx in (0,2,3,6,7,10,11):
            x=out[idx]; ranked=np.full_like(x,np.nan)
            for t in range(n):
                ok=np.isfinite(x[t])
                if ok.sum()>1:ranked[t,ok]=rankdata(x[t,ok])/ok.sum()-.5
            add("rank_"+names[idx],ranked)
        for idx in (0,3,7):
            x=out[idx]; mean=np.nanmean(x,axis=1); std=np.nanstd(x,axis=1)
            add("market_mean_"+names[idx],np.broadcast_to(mean[:,None],(n,m)))
            add("market_std_"+names[idx],np.broadcast_to(std[:,None],(n,m)))
    matrix=np.stack(out,axis=-1)
    # NaN must never create a trade on an unobserved decision candle.
    valid=np.isfinite(a.bars).all(axis=2)&np.isfinite(matrix).all(axis=2)
    return np.nan_to_num(matrix),valid,names


def schedule(a,horizon):
    """Known hourly session boundaries determine permissible scheduled pairs."""
    by_time={t:i for i,t in enumerate(a.clock)}
    ent=np.full(len(a.clock),-1,int); ext=ent.copy()
    for i,t in enumerate(a.clock):
        e=t+timedelta(hours=1); x=t+timedelta(hours=horizon)
        if x.date()==t.date() and x.hour<18:
            ent[i]=by_time.get(e,-1); ext[i]=by_time.get(x,-1)
    return ent,ext


def labels(a,ent,ext):
    y=np.full(a.bars.shape[:2],np.nan)
    ids=np.flatnonzero((ent>=0)&(ext>=0))
    y[ids]=a.bars[ext[ids],:,3]/a.bars[ent[ids],:,0]-1
    return y


def replay(a,scores,valid,ent,ext,indices,k,threshold,capital=1e6,cost_multiplier=1.0):
    """Causal decisions; fill quantities at next open, close on schedule.

    Full exit volume is capacity constrained. Unfilled positions are carried
    to later candles and block new allocations until flat. A missing exit
    quote cannot remove a losing trade. Execution uses ex-post bar volume as
    a capacity proxy, not an observable pre-trade feature.
    """
    if not len(indices):
        return dict(net=0.,drawdown=0.,trades=0,turnover=0.,gross=0.,fees=0.,exposure=0.,unclosed=0)
    cash=float(capital); peak=cash; dd=0.; cost=0.; turnover=0.; fills=0
    position=np.zeros(len(a.symbols),dtype=int); last=np.zeros(len(a.symbols))
    due=-1; queued=None; exposure=[]; decision_set=set(map(int,indices))
    buy=BUY*cost_multiplier; sell=SELL*cost_multiplier
    for t in range(int(indices[0]),int(indices[-1])+1):
        op,hi,lo,cl,vol=a.bars[t].T
        available=np.isfinite(a.bars[t]).all(axis=1)
        used=np.zeros(len(a.symbols), dtype=int)
        if queued is not None and t==queued[0]:
            chosen=queued[2]
            budget=cash/len(chosen)
            for j in chosen:
                if not available[j]:continue
                qty=int(min(budget/(op[j]*(1+buy)),vol[j]*CAP)//a.lots[j])*a.lots[j]
                if qty<=0:continue
                amount=qty*op[j]; fee=amount*buy
                if amount+fee>cash:continue
                cash-=amount+fee; cost+=fee; turnover+=amount; fills+=1;position[j]+=qty;last[j]=op[j];used[j]+=qty
            due=queued[1];queued=None
        last=np.where(available,cl,last)
        marked=float(position@last)
        exposure.append(marked/(cash+marked) if cash+marked>0 else 0)
        if due>=0 and t>=due:
            for j in np.flatnonzero((position>0)&available):
                qty=min(position[j],int(max(0,vol[j]*CAP-used[j])//a.lots[j])*a.lots[j])
                if qty<=0:continue
                amount=qty*cl[j];fee=amount*sell
                cash+=amount-fee;cost+=fee;turnover+=amount;fills+=1;position[j]-=qty
            if not position.any():due=-1
        nav=cash+float(position@last);peak=max(peak,nav);dd=max(dd,1-nav/peak)
        if t not in decision_set or position.any() or queued is not None:continue
        if ent[t]<0 or ext[t]<0 or ext[t]>indices[-1]:continue
        # Only decision-time information determines eligibility.
        eligible=np.flatnonzero(valid[t]&np.isfinite(scores[t])&(scores[t]>threshold))
        if eligible.size:
            chosen=eligible[np.argsort(-scores[t,eligible],kind="stable")[:k]]
            queued=(ent[t],ext[t],chosen)
    # Liability of remaining inventory: mark last known quote and reserve exit cost.
    value=float(position@last); exit_reserve=value*sell
    nav=cash+value-exit_reserve
    cost+=exit_reserve
    dd=max(dd,1-nav/peak)
    return dict(net=nav/capital-1,drawdown=dd,trades=fills,turnover=turnover/capital,
                gross=(nav-capital+cost)/capital,fees=cost,exposure=float(np.mean(exposure)),
                unclosed=int(position.sum()))


def model_scores(name,x,y,train,valid,seed):
    mask=train[:,None]&valid&np.isfinite(y)
    if mask.sum()<100:raise ValueError("insufficient labelled training cells")
    xx=x[mask];yy=np.clip(y[mask],-.1,.1)*100
    if name=="ridge": estimator=make_pipeline(StandardScaler(),Ridge(alpha=150))
    elif name=="tree": estimator=HistGradientBoostingRegressor(max_iter=70,max_leaf_nodes=7,min_samples_leaf=100,l2_regularization=10,random_state=seed)
    elif name=="mlp": estimator=make_pipeline(StandardScaler(),MLPRegressor(hidden_layer_sizes=(24,),alpha=.3,max_iter=45,random_state=seed,early_stopping=False))
    else: raise ValueError(name)
    estimator.fit(xx,yy)
    return estimator.predict(x.reshape(-1,x.shape[-1])).reshape(y.shape)/100


def cycle(a,seed=17,models=("ridge","tree","mlp"),horizons=(1,3,6),validation_months=1):
    x,valid,names=features(a)
    months=np.array([t.strftime("%Y-%m") for t in a.clock])
    # January–August rolling evaluations.
    test_months=sorted(set(months)&{f"2026-{i:02}" for i in range(1,9)})
    cash_result=dict(net=0.,drawdown=0.,trades=0,turnover=0.,gross=0.,fees=0.,exposure=0.,unclosed=0)
    for test_month in test_months:
        previous=sorted(m for m in set(months) if m<test_month)[-validation_months:]
        train=months<previous[0]
        val=[np.flatnonzero(months==m) for m in previous]
        test=np.flatnonzero(months==test_month)
        best=(0.,None,None,None,None,[cash_result]*len(val))
        tried=0; active=[]
        for h in horizons:
            ent,ext=schedule(a,h);y=labels(a,ent,ext)
            # Purge labels crossing the train boundary.
            train_h=train.copy();ii=np.flatnonzero(ext>=0);train_h[ii]&=train[ext[ii]]
            train_h[ext<0]=False
            for name in models:
                scores=model_scores(name,x,y,train_h,valid,seed)
                for k in (1,3,6):
                    for threshold in (.0007,.0015,.003):
                        val_result=[replay(a,scores,valid,ent,ext,ids,k,threshold) for ids in val]
                        tried+=1
                        if all(v["trades"]>=10 for v in val_result):
                            score=min(v["net"]-.25*v["drawdown"] for v in val_result)
                            candidate=(score,(name,h,k,threshold),scores,ent,ext,val_result)
                            active.append(candidate)
                            if score>best[0]:
                                best=candidate
        score,recipe,scores,ent,ext,v=best
        if recipe is None:
            result=cash_result;stress=cash_result
        else:
            _,_,k,threshold=recipe
            result=replay(a,scores,valid,ent,ext,test,k,threshold)
            stress=replay(a,scores,valid,ent,ext,test,k,threshold,cost_multiplier=2)
        best_active=max(active,key=lambda j:j[0],default=None)
        active_diagnostic=None
        if best_active is not None:
            av,ar,ax,ae,az,_=best_active
            active_diagnostic=dict(recipe=ar,validation_score=av,
                test=replay(a,ax,valid,ae,az,test,ar[2],ar[3]))
        yield dict(test_month=test_month,validation_months=previous,candidates=tried,
                   active_candidates=len(active),recipe=recipe,validation=v,test=result,
                   doubled_cost_test=stress,meets_target=bool(result["net"]>=TARGET),
                   best_active=active_diagnostic)


def main():
    p=argparse.ArgumentParser()
    p.add_argument("archive",type=Path);p.add_argument("--seed",type=int,default=17)
    p.add_argument("--models",nargs="+",default=["ridge","tree","mlp"])
    p.add_argument("--validation-months",type=int,choices=(1,2),default=1)
    p.add_argument("--output",type=Path,required=True)
    args=p.parse_args()
    a=load(args.archive)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with args.output.open("w") as f:
        header=dict(archive_sha256=a.hashes,rows=int(np.isfinite(a.bars).all(2).sum()),symbols=len(a.symbols),
                    target=TARGET,buy_cost=BUY,sell_cost=SELL,seed=args.seed,models=args.models,validation_months=args.validation_months)
        print(json.dumps(header),file=f,flush=True)
        for row in cycle(a,args.seed,args.models,validation_months=args.validation_months):
            line=json.dumps(row);print(line,file=f,flush=True);print(line,flush=True)


if __name__=="__main__":
    main()
