"""Fixed-rule and adaptive cross-sectional research, daily 2024–2026.

All signals use closed bars. Hypothetical short borrowing, never live execution.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import warnings

import numpy as np

from daily_horizon_research import load_daily, schedule_days
from research_cycle import BUY, SELL, TARGET
from two_sided_research import replay


def signals(a):
    cl=a.bars[:,:,3];volume=a.bars[:,:,4]
    n,m=cl.shape
    out={name:np.zeros((n,m)) for name in ("trend","reversal","relative","adaptive","neutral")}
    valid=np.zeros((n,m),bool)
    with warnings.catch_warnings(), np.errstate(divide="ignore",invalid="ignore"):
        warnings.simplefilter("ignore",RuntimeWarning)
        for t in range(60,n):
            window=cl[t-60:t+1]
            rr=np.diff(np.log(window),axis=0)
            vol=np.nanstd(rr[-20:],axis=0)
            r5=cl[t]/cl[t-5]-1;r20=cl[t]/cl[t-20]-1;r60=cl[t]/cl[t-60]-1
            liquid=np.nanmedian(volume[t-20:t]*cl[t-20:t],axis=0)
            ok=np.isfinite(window).all(0)&np.isfinite(vol)&(vol>.001)&(liquid>=5e6)
            if ok.sum()<8:continue
            trend=(.65*r20+.35*r60)/np.maximum(vol*np.sqrt(20),.005)
            rev=-r5/np.maximum(vol*np.sqrt(5),.005)
            relative=trend-np.nanmedian(trend[ok])
            market_trend=float(np.nanmedian(r20[ok]))
            breadth=float(np.mean(r20[ok]>0))
            out["trend"][t]=trend
            out["reversal"][t]=rev
            out["relative"][t]=relative
            out["adaptive"][t]=trend if abs(market_trend)>.025 and (breadth>.65 or breadth<.35) else rev
            # Explicit balanced selection, two or four pairs later at replay.
            out["neutral"][t]=relative
            valid[t]=ok
    return out,valid


def paired_scores(scores,valid,k,threshold):
    """Equal number of opposite legs, chosen exclusively at decision time."""
    result=np.zeros_like(scores)
    for t in range(len(scores)):
        long=np.flatnonzero(valid[t]&(scores[t]>threshold))
        short=np.flatnonzero(valid[t]&(scores[t]<-threshold))
        n=min(len(long),len(short),k//2)
        if n:
            l=long[np.argsort(-scores[t,long],kind="stable")[:n]]
            s=short[np.argsort(scores[t,short],kind="stable")[:n]]
            result[t,l]=1
            result[t,s]=-1
    return result


def variants(a):
    out,valid=signals(a)
    for kind,score in out.items():
        for h in (3,5,10):
            ent,ext=schedule_days(len(a.clock),h)
            for k in (2,4,6):
                for threshold in (.4,.8,1.2):
                    s=paired_scores(score,valid,k,threshold) if kind=="neutral" else score
                    yield (kind,h,k,threshold),s,valid,ent,ext,.1 if kind=="neutral" else threshold


def run(a):
    months=np.array([t.strftime("%Y-%m") for t in a.clock])
    configs=list(variants(a))
    val=np.flatnonzero((months>="2023-01")&(months<"2024-01"))
    test=np.flatnonzero((months>="2024-01")&(months<="2026-08"))
    rows=[]
    for recipe,s,valid,ent,ext,th in configs:
        _,_,k,_=recipe
        v=replay(a,s,valid,ent,ext,val,k,th)
        if v["trades"]>=20:
            rows.append((v["net"]-.75*v["drawdown"],recipe,s,valid,ent,ext,th,v))
    rows.sort(key=lambda c:c[0],reverse=True)
    results={}
    for kind in ("trend","reversal","relative","adaptive","neutral","all"):
        best=next((x for x in rows if kind=="all" or x[1][0]==kind),None)
        if best is None:continue
        quality,recipe,s,valid,ent,ext,th,v=best
        _,_,k,_=recipe
        if quality<=0:
            results[kind]={"recipe":recipe,"validation":v,"selected":False}
            continue
        r=replay(a,s,valid,ent,ext,test,k,th)
        stress=replay(a,s,valid,ent,ext,test,k,th,borrow_rate=.40,cost_multiplier=2)
        monthly={}
        for month in sorted(set(months)&set(months[test])):
            ids=np.flatnonzero(months==month)
            monthly[month]=replay(a,s,valid,ent,ext,ids,k,th)
        results[kind]=dict(recipe=recipe,validation=v,selected=True,test=r,stress=stress,monthly=monthly)
    # Adaptive parameter selection: only look at preceding six complete months.
    # Cache each candidate/month independently, so no test month picks itself.
    unique=sorted(set(months))
    cache={}
    def score_for(i,month):
        key=(i,month)
        if key not in cache:
            recipe,s,valid,ent,ext,th=configs[i]
            cache[key]=replay(a,s,valid,ent,ext,np.flatnonzero(months==month),recipe[2],th)
        return cache[key]
    rolling=[]
    for month in sorted(set(months[test])):
        prev=unique[unique.index(month)-6:unique.index(month)]
        candidates=[]
        for i in range(len(configs)):
            rs=[score_for(i,m) for m in prev]
            if sum(r["trades"] for r in rs)<12 or sum(r["net"]>0 for r in rs)<4:
                continue
            returns=np.array([r["net"] for r in rs])
            value=float(np.mean(returns)-.5*np.std(returns)-.5*max(r["drawdown"] for r in rs))
            if value>0:candidates.append((value,i))
        if candidates:
            _,i=max(candidates)
            recipe,s,valid,ent,ext,th=configs[i]
            r=score_for(i,month)
            stress=replay(a,s,valid,ent,ext,np.flatnonzero(months==month),recipe[2],th,borrow_rate=.40,cost_multiplier=2)
            rolling.append(dict(month=month,recipe=recipe,test=r,stress=stress))
        else:
            rolling.append(dict(month=month,recipe=None,test={"net":0,"drawdown":0,"trades":0},stress={"net":0}))
    return dict(data_hashes=a.hashes,recipes=len(configs),fixed_validation="2023",fixed_test="2024-01–2026-08",
                fixed=results,rolling=rolling,borrow_assumption=.20,target=TARGET)


def main():
    p=argparse.ArgumentParser();p.add_argument("archive",type=Path);p.add_argument("--output",type=Path,required=True)
    args=p.parse_args()
    result=run(load_daily(args.archive))
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2))
    print("complete",flush=True)


if __name__=="__main__":
    main()
