"""Diagnostic counterfactual: test whether longer holds recover a durable edge.

Not an intraday deployment recipe. Daily bars may include non-main sessions.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from datetime import datetime
from pathlib import Path

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from research_cycle import Archive, BUY, SELL, TARGET, features, labels, replay


def load_daily(root):
    with (root/"instruments.csv").open(encoding="utf-8-sig") as f:
        lots={r["ticker"]:int(r["lot_size"]) for r in csv.DictReader(f)}
    names=sorted(lots);maps=[];hashes={}
    for s in names:
        raw=(root/(s+".csv")).read_bytes();hashes[s]=hashlib.sha256(raw).hexdigest()
        rows={}
        for r in csv.DictReader(raw.decode("utf-8-sig").splitlines()):
            if r["session"]!="REGULAR":
                continue
            t=datetime.fromisoformat(r["datetime_msk"]).replace(hour=0,minute=0,second=0,microsecond=0)
            b=np.array([float(r[k]) for k in ("open","high","low","close","volume")])
            if not np.isfinite(b).all() or min(b)<=0 or b[2]>min(b[[0,3]]) or b[1]<max(b[[0,3]]):
                continue
            if t in rows:
                raise ValueError(f"duplicate daily candle {s}")
            rows[t]=b
        maps.append(rows)
    clock=sorted(set().union(*(set(m) for m in maps)))
    pos={t:i for i,t in enumerate(clock)}
    bars=np.full((len(clock),len(names),5),np.nan)
    for j,m in enumerate(maps):
        for t,b in m.items():
            bars[pos[t],j]=b
    return Archive(clock,names,np.array([lots[s] for s in names]),bars,hashes)


def schedule_days(n,horizon):
    ent=np.arange(n)+1;ext=np.arange(n)+horizon
    beyond=ext>=n
    ent[beyond]=-1;ext[beyond]=-1
    return ent,ext


def scores_for(kind,x,y,valid,train):
    mask=valid&train[:,None]&np.isfinite(y)
    rows=np.broadcast_to(np.arange(len(train))[:,None],mask.shape)[mask]
    weights=np.exp2((rows-rows.max())/126)
    yy=np.clip(y[mask],-.15,.15)*100
    if kind=="ridge":
        model=make_pipeline(StandardScaler(),Ridge(alpha=150))
        model.fit(x[mask],yy,ridge__sample_weight=weights)
    else:
        model=HistGradientBoostingRegressor(max_iter=100,max_leaf_nodes=7,min_samples_leaf=100,
            l2_regularization=20,learning_rate=.05,random_state=17)
        model.fit(x[mask],yy,sample_weight=weights)
    return model.predict(x.reshape(-1,x.shape[-1])).reshape(y.shape)/100


def cycle(a):
    x,valid,_=features(a)
    months=np.array([t.strftime("%Y-%m") for t in a.clock])
    for month in sorted(set(months)&{f"2026-{i:02}" for i in range(1,9)}):
        prior=sorted(m for m in set(months) if m<month)[-3:]
        train=months<prior[0];vals=[np.flatnonzero(months==v) for v in prior]
        test=np.flatnonzero(months==month);candidates=[]
        for h in (1,3,5,10):
            ent,ext=schedule_days(len(months),h);y=labels(a,ent,ext)
            safe=train&(ext>=0);ids=np.flatnonzero(ext>=0);safe[ids]&=train[ext[ids]]
            scores={m:scores_for(m,x,y,valid,safe) for m in ("ridge","tree")}
            scores["blend"]=(scores["ridge"]+scores["tree"])/2
            for kind,s in scores.items():
                for k in (1,3,6):
                    for threshold in (.001,.003,.006):
                        rs=[replay(a,s,valid,ent,ext,v,k,threshold) for v in vals]
                        if min(r["trades"] for r in rs)<2:
                            continue
                        value=min(r["net"]-.25*r["drawdown"] for r in rs)
                        candidates.append((value,(kind,h,k,threshold),s,ent,ext,rs))
        best=max(candidates,key=lambda c:c[0],default=None)
        row=dict(month=month,validation_months=prior,eligible_recipes=len(candidates),tested_recipes=108,chosen=None)
        if best:
            value,recipe,s,ent,ext,rs=best
            _,_,k,threshold=recipe
            result=replay(a,s,valid,ent,ext,test,k,threshold)
            row["best_active"]=dict(recipe=recipe,validation=rs,score=value,test=result)
            if value>0:
                row["chosen"]=recipe;row["test"]=result
                row["stress"]=replay(a,s,valid,ent,ext,test,k,threshold,cost_multiplier=2)
        if row["chosen"] is None:
            row["test"]=dict(net=0.,drawdown=0.,trades=0,turnover=0.,gross=0.,fees=0.,exposure=0.,unclosed=0)
            row["stress"]=row["test"].copy()
        row["target_reached"]=bool(row["test"]["net"]>=TARGET)
        yield row


def main():
    p=argparse.ArgumentParser();p.add_argument("archive",type=Path)
    p.add_argument("--output",type=Path,required=True);args=p.parse_args()
    a=load_daily(args.archive)
    with args.output.open("w") as f:
        print(json.dumps(dict(daily_sha256=a.hashes, symbols=len(a.symbols),buy=BUY,sell=SELL,
            validation_months=3,diagnostic="daily holding; not main-session intraday")) ,file=f,flush=True)
        for row in cycle(a):
            print(json.dumps(row),file=f,flush=True)
            print(row["month"],row["chosen"],row["test"]["net"],flush=True)


if __name__=="__main__":
    main()
