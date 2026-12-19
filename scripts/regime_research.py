"""Research-only daily-context + opening-session strategy, causal walk-forward."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import warnings
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from research_cycle import Archive, BUY, SELL, TARGET, features, labels, replay, schedule


def load_hours(root):
    """Include morning observations, but trades are restricted to 10–18 Moscow."""
    with (root / "instruments.csv").open(encoding="utf-8-sig") as f:
        lots = {r["ticker"]: int(r["lot_size"]) for r in csv.DictReader(f)}
    names = sorted(lots)
    maps, hashes = [], {}
    for symbol in names:
        raw = (root / (symbol + ".csv")).read_bytes()
        hashes[symbol] = hashlib.sha256(raw).hexdigest()
        rows = {}
        for r in csv.DictReader(raw.decode("utf-8-sig").splitlines()):
            t = datetime.fromisoformat(r["datetime_msk"])
            if r["session"] != "REGULAR" or not 6 <= t.hour < 18:
                continue
            bar = np.array([float(r[k]) for k in ("open", "high", "low", "close", "volume")])
            if not np.isfinite(bar).all() or min(bar) <= 0 or bar[2] > min(bar[[0,3]]) or bar[1] < max(bar[[0,3]]):
                continue
            if t in rows:
                raise ValueError(f"duplicate candle {symbol} {t}")
            rows[t] = bar
        maps.append(rows)
    days = sorted({t.replace(hour=0, minute=0, second=0, microsecond=0) for m in maps for t in m})
    clock = [d + timedelta(hours=h) for d in days for h in range(6,18)]
    positions = {t:i for i,t in enumerate(clock)}
    bars = np.full((len(clock),len(names),5),np.nan)
    for j,m in enumerate(maps):
        for t,bar in m.items():
            bars[positions[t],j] = bar
    return Archive(clock,names,np.array([lots[s] for s in names]),bars,hashes)


def daily_context(root, a):
    """For every hourly row, retrieve only dates strictly before its date.

    Daily OHLCV timestamp denotes the session date, not opening availability.
    No forward fill over a long halt: latest daily observation must be <=7 days old.
    """
    days = np.array([np.datetime64(t.date()) for t in a.clock])
    result = np.full((*a.bars.shape[:2], 8),np.nan)
    prior_close = np.full(a.bars.shape[:2], np.nan)
    hashes = {}
    for j,s in enumerate(a.symbols):
        raw=(root/(s+".csv")).read_bytes()
        hashes[s]=hashlib.sha256(raw).hexdigest()
        rows=[]
        for r in csv.DictReader(raw.decode("utf-8-sig").splitlines()):
            if r["session"] != "REGULAR":
                continue
            d=np.datetime64(datetime.fromisoformat(r["datetime_msk"]).date())
            bar=np.array([float(r[k]) for k in ("open","high","low","close","volume")])
            if np.isfinite(bar).all() and min(bar)>0:
                rows.append((d,bar))
        rows.sort(key=lambda r:r[0])
        stamps=np.array([d for d,_ in rows])
        if len(set(stamps))!=len(stamps):
            raise ValueError(f"duplicate daily candle {s}")
        b=np.array([v for _,v in rows])
        op,hi,lo,cl,vol=b.T
        f=np.full((len(b),8),np.nan)
        for t in range(21,len(b)):
            window=cl[t-20:t+1]
            f[t]=[cl[t]/cl[t-1]-1,cl[t]/cl[t-5]-1,cl[t]/cl[t-20]-1,
                  np.std(np.diff(np.log(window))), (hi[t]-lo[t])/op[t],
                  cl[t]/op[t]-1,np.log(vol[t]/np.median(vol[t-20:t])),
                  np.log(np.median(vol[t-20:t]*cl[t-20:t]))]
        idx=np.searchsorted(stamps,days,side="left")-1
        good=(idx>=21)&((days-stamps[np.maximum(idx,0)])<=np.timedelta64(7,"D"))
        result[good,j]=f[idx[good]]
        prior_close[good,j]=cl[idx[good]]
    return result,prior_close,hashes


def extended_features(a, root):
    d, prior, hashes=daily_context(root,a)
    basic, _, _=features(a)
    op,hi,lo,cl,vol=a.bars.transpose(2,0,1)
    morning=np.full((*cl.shape,5),np.nan)
    # The row is usable after the hourly candle closes; session features only
    # consume the prefix through that row, never the rest of the day.
    with warnings.catch_warnings(), np.errstate(divide="ignore",invalid="ignore"):
        warnings.simplefilter("ignore",RuntimeWarning)
        for t,stamp in enumerate(a.clock):
            i=t-(stamp.hour-6)
            prefix=slice(i,t+1)
            first=op[i]
            morning[t]=np.stack([cl[t]/first-1,cl[t]/prior[t]-1,
                (cl[t]-np.nanmin(lo[prefix],axis=0))/np.maximum(np.nanmax(hi[prefix],axis=0)-np.nanmin(lo[prefix],axis=0),1e-10)-.5,
                cl[t]/np.nanmax(hi[prefix],axis=0)-1,
                np.log(np.nansum(vol[prefix]*cl[prefix],axis=0)+1)],axis=-1)
        full=np.concatenate([basic,d,morning],axis=-1)
        extras=np.concatenate([d,morning],axis=-1)
        # Relative strength measured across stocks at the same completed time.
        mean=np.nanmean(extras,axis=1,keepdims=True)
        std=np.nanstd(extras,axis=1,keepdims=True)
        relative=(extras-mean)/np.maximum(std,1e-8)
        market=np.broadcast_to(mean,extras.shape)
        full=np.concatenate([full,relative,market],axis=-1)
    valid=np.isfinite(a.bars).all(2)&np.isfinite(d).all(2)&np.isfinite(morning).all(2)
    return np.nan_to_num(full,nan=0,posinf=0,neginf=0),valid,hashes


def fit_scores(kind,x,y,valid,train,seed=17):
    m=train[:,None]&valid&np.isfinite(y)
    if m.sum()<500:
        raise ValueError("insufficient training cells")
    # Recency weights decay smoothly; no future information is used.
    rows=np.broadcast_to(np.arange(len(train))[:,None],m.shape)[m]
    w=np.exp2((rows-rows.max())/(12*60))
    target=np.clip(y[m],-.08,.08)*100
    if kind=="ridge":
        model=make_pipeline(StandardScaler(),Ridge(alpha=400))
        model.fit(x[m],target,ridge__sample_weight=w)
    elif kind=="tree":
        model=HistGradientBoostingRegressor(max_iter=100,max_leaf_nodes=9,
            min_samples_leaf=150,l2_regularization=20,learning_rate=.05,random_state=seed)
        model.fit(x[m],target,sample_weight=w)
    elif kind=="catboost":
        from catboost import CatBoostRegressor
        model=CatBoostRegressor(iterations=160,depth=4,learning_rate=.04,l2_leaf_reg=12,
            random_seed=seed,thread_count=1,verbose=False,allow_writing_files=False)
        model.fit(x[m],target,sample_weight=w)
    else:
        raise ValueError(kind)
    return model.predict(x.reshape(-1,x.shape[-1])).reshape(y.shape)/100


def cycle(a,x,valid,validation_months=2):
    months=np.array([t.strftime("%Y-%m") for t in a.clock])
    # Morning 09–10 is the last observation before main-session entry at 10.
    decision=np.array([9<=t.hour<=16 for t in a.clock])
    eligible=valid&decision[:,None]
    for month in sorted(set(months)&{f"2026-{i:02}" for i in range(1,9)}):
        previous=sorted(m for m in set(months) if m<month)[-validation_months:]
        train=months<previous[0]
        vals=[np.flatnonzero(months==v) for v in previous]
        test=np.flatnonzero(months==month)
        candidates=[]
        for h in (1,2,4,6):
            ent,ext=schedule(a,h)
            y=labels(a,ent,ext)
            safe=train&decision&(ext>=0)
            ids=np.flatnonzero(ext>=0)
            safe[ids]&=train[ext[ids]]
            scores_by_kind={kind:fit_scores(kind,x,y,eligible,safe) for kind in ("ridge","tree")}
            scores_by_kind["blend"]=(scores_by_kind["ridge"]+scores_by_kind["tree"])/2
            for kind,scores in scores_by_kind.items():
                for k in (1,3):
                    for threshold in (.001,.002,.004):
                        results=[replay(a,scores,eligible,ent,ext,v,k,threshold) for v in vals]
                        # Discount weak performance and require repeated executions.
                        if min(r["trades"] for r in results)<12:
                            continue
                        value=min(r["net"]-.25*r["drawdown"] for r in results)
                        candidates.append((value,(kind,h,k,threshold),scores,ent,ext,results))
        candidates.sort(key=lambda c:c[0],reverse=True)
        active=candidates[0] if candidates else None
        row=dict(month=month,validation_months=previous,eligible_recipes=len(candidates),
                 tested_recipes=72,chosen=None)
        if active:
            value,recipe,scores,ent,ext,results=active
            _,_,k,threshold=recipe
            # This diagnostic is not selected by test and never changes the chosen recipe.
            row["best_active"]=dict(recipe=recipe,validation=results,score=value,
                test=replay(a,scores,eligible,ent,ext,test,k,threshold))
            if value>0:
                row["chosen"]=recipe
                row["test"]=row["best_active"]["test"]
                row["stress"]=replay(a,scores,eligible,ent,ext,test,k,threshold,cost_multiplier=2)
        if row["chosen"] is None:
            zero=dict(net=0.,drawdown=0.,trades=0,turnover=0.,gross=0.,fees=0.,exposure=0.,unclosed=0)
            row["test"]=zero
            row["stress"]=zero.copy()
        row["target_reached"]=bool(row["test"]["net"]>=TARGET)
        yield row


def main():
    p=argparse.ArgumentParser()
    p.add_argument("hourly",type=Path)
    p.add_argument("daily",type=Path)
    p.add_argument("--validation-months",type=int,choices=(1,2),default=2)
    p.add_argument("--output",type=Path,required=True)
    args=p.parse_args()
    a=load_hours(args.hourly)
    x,valid,hashes=extended_features(a,args.daily)
    with args.output.open("w") as f:
        print(json.dumps(dict(hourly_sha256=a.hashes,daily_sha256=hashes,features=x.shape[-1],
            symbols=len(a.symbols),buy=BUY,sell=SELL,validation_months=args.validation_months)),file=f,flush=True)
        for row in cycle(a,x,valid,args.validation_months):
            print(json.dumps(row),file=f,flush=True)
            print(row["month"],row["chosen"],row["test"]["net"],flush=True)


if __name__=="__main__":
    main()
