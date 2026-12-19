"""Conservative long-only stop/target experiments on archived hourly bars."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from regime_research import load_hours, extended_features, fit_scores
from research_cycle import BUY, SELL, CAP, TARGET, schedule


def exit_quote(bar, entry, stop, target, deadline=False):
    """Use a stop-first convention when OHLC cannot resolve the path.

    A gap through stop fills at open (not at stop). Favorable gap fills at
    target, conservatively. None means continue holding. No price improvement.
    """
    op,hi,lo,cl,_=bar
    if not np.isfinite(bar).all():
        return None
    sl=entry*(1-stop)
    tp=entry*(1+target)
    if op<=sl:
        return float(op),"stop_gap"
    if op>=tp:
        return float(tp),"target_gap"
    if lo<=sl:
        return float(sl),"stop"
    if hi>=tp:
        return float(tp),"target"
    if deadline:
        return float(cl),"time"
    return None


def barrier_labels(a,ent,ext,stop,target):
    y=np.full(a.bars.shape[:2],np.nan)
    for t in np.flatnonzero((ent>=0)&(ext>=0)):
        e,z=ent[t],ext[t]
        for j in range(len(a.symbols)):
            path=a.bars[e:z+1,j]
            if not np.isfinite(path).all():
                continue
            entry=path[0,0]
            for i,bar in enumerate(path):
                q=exit_quote(bar,entry,stop,target,i==len(path)-1)
                if q is not None:
                    y[t,j]=q[0]/entry-1
                    break
    return y


def replay_barriers(a,scores,valid,ent,ext,indices,threshold,stop,target,cost_multiplier=1,capital=1e6):
    cash=float(capital);peak=cash;dd=fees=turnover=0.;fills=0
    j=-1;qty=0;entry=last=0.;due=-1;queued=None;forced=False
    reasons={}; exposure=[]
    buy=BUY*cost_multiplier;sell=SELL*cost_multiplier
    for t in range(int(indices[0]),int(indices[-1])+1):
        used=0
        if queued is not None and queued[0]==t:
            _,j,due,planned_volume=queued
            bar=a.bars[t,j]
            if np.isfinite(bar).all():
                entry=last=float(bar[0])
                lot=a.lots[j]
                qty=int(min(cash/(entry*(1+buy)),CAP*min(planned_volume,bar[4]))//lot)*lot
                if qty:
                    notional=qty*entry
                    cash-=notional*(1+buy);fees+=notional*buy;turnover+=notional;fills+=1
                    used=qty
            queued=None
        if qty:
            bar=a.bars[t,j]
            if np.isfinite(bar).all():
                last=float(bar[3])
                q=(float(bar[0]),"deferred") if forced else exit_quote(bar,entry,stop,target,t>=due)
                if q is not None:
                    px,reason=q
                    lot=a.lots[j]
                    done=min(qty,int(max(0,CAP*bar[4]-used)//lot)*lot)
                    if done:
                        amount=done*px
                        cash+=amount*(1-sell);fees+=amount*sell;turnover+=amount;fills+=1
                        qty-=done;reasons[reason]=reasons.get(reason,0)+1
                    forced=bool(qty)
            elif t>=due:
                forced=True
        nav=cash+qty*last
        peak=max(peak,nav);dd=max(dd,1-nav/peak)
        exposure.append(qty*last/nav if nav else 0)
        if qty or queued is not None or not (ent[t]>=0 and 0<=ext[t]<=indices[-1]):
            continue
        candidates=np.flatnonzero(valid[t]&np.isfinite(scores[t])&(scores[t]>threshold))
        if candidates.size:
            j=int(candidates[np.argmax(scores[t,candidates])])
            queued=(ent[t],j,ext[t],a.bars[t,j,4])
    reserve=qty*last*sell
    nav=cash+qty*last-reserve
    fees+=reserve
    dd=max(dd,1-nav/peak)
    return dict(net=nav/capital-1,gross=(nav-capital+fees)/capital,drawdown=dd,fees=fees,
                trades=fills,turnover=turnover/capital,unclosed=int(qty),reasons=reasons,
                exposure=float(np.mean(exposure)))


def cycle(a,x,valid,profiles=((.005,.01),(.01,.02)),models=("ridge","tree"),horizons=(2,4,6)):
    months=np.array([t.strftime("%Y-%m") for t in a.clock])
    decision=np.array([9<=t.hour<=16 for t in a.clock])
    valid=valid&decision[:,None]
    label_cache={}
    for month in sorted(set(months)&{f"2026-{i:02}" for i in range(1,9)}):
        prior=sorted(m for m in set(months) if m<month)[-2:]
        train=months<prior[0]
        vals=[np.flatnonzero(months==v) for v in prior]
        test=np.flatnonzero(months==month)
        candidates=[]
        for h in horizons:
            ent,ext=schedule(a,h)
            ids=np.flatnonzero(ext>=0)
            safe=train&decision&(ext>=0)
            safe[ids]&=train[ext[ids]]
            for stop,target in profiles:
                key=(h,stop,target)
                if key not in label_cache:
                    label_cache[key]=barrier_labels(a,ent,ext,stop,target)
                y=label_cache[key]
                for kind in models:
                    scores=fit_scores(kind,x,y,valid,safe)
                    for threshold in (.001,.002,.003):
                        results=[replay_barriers(a,scores,valid,ent,ext,v,threshold,stop,target) for v in vals]
                        if min(r["trades"] for r in results)<12:
                            continue
                        value=min(r["net"]-.25*r["drawdown"] for r in results)
                        candidates.append((value,(kind,h,stop,target,threshold),scores,ent,ext,results))
        active=max(candidates,key=lambda c:c[0],default=None)
        row=dict(month=month,validation_months=prior,eligible_recipes=len(candidates),tested_recipes=len(profiles)*len(models)*len(horizons)*3,chosen=None)
        if active:
            value,recipe,scores,ent,ext,results=active
            _,_,stop,target,threshold=recipe
            result=replay_barriers(a,scores,valid,ent,ext,test,threshold,stop,target)
            row["best_active"]=dict(recipe=recipe,validation=results,score=value,test=result)
            if value>0:
                row["chosen"]=recipe;row["test"]=result
                row["stress"]=replay_barriers(a,scores,valid,ent,ext,test,threshold,stop,target,2)
        if row["chosen"] is None:
            row["test"]=dict(net=0.,drawdown=0.,trades=0,turnover=0.,gross=0.,fees=0.,exposure=0.,unclosed=0,reasons={})
            row["stress"]=row["test"].copy()
        row["target_reached"]=bool(row["test"]["net"]>=TARGET)
        yield row


def main():
    p=argparse.ArgumentParser()
    p.add_argument("hourly",type=Path);p.add_argument("daily",type=Path)
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--asymmetric",action="store_true",help="Historical asymmetric-exit hypothesis, not a deployment preset")
    args=p.parse_args()
    profiles=((.004,.05),) if args.asymmetric else ((.005,.01),(.01,.02))
    models=("ridge","catboost") if args.asymmetric else ("ridge","tree")
    horizons=(3,6) if args.asymmetric else (2,4,6)
    a=load_hours(args.hourly);x,valid,hashes=extended_features(a,args.daily)
    with args.output.open("w") as f:
        print(json.dumps(dict(hourly_sha256=a.hashes,daily_sha256=hashes,features=x.shape[-1],
            symbols=len(a.symbols),buy=BUY,sell=SELL,validation_months=2,profiles=profiles,models=models,horizons=horizons)),file=f,flush=True)
        for row in cycle(a,x,valid,profiles,models,horizons):
            print(json.dumps(row),file=f,flush=True)
            print(row["month"],row["chosen"],row["test"]["net"],flush=True)


if __name__=="__main__":
    main()
