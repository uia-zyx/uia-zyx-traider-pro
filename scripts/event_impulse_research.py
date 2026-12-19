"""Research-only: event/volume breakout and failed-breakdown recovery on hourly MOEX.

Past monthly validation selects a fixed recipe, no current-month tuning.
"""
from __future__ import annotations

import argparse
import json
import warnings
from itertools import product
from pathlib import Path
import numpy as np
from research_cycle import load, schedule, TARGET
from barrier_research import replay_barriers


def signals(a):
    op, hi, lo, cl, vo = a.bars.transpose(2, 0, 1)
    n,m=cl.shape
    scores={k:np.full((n,m),np.nan) for k in ("breakout","recovery","relative_impulse")}
    valid=np.zeros((n,m),bool)
    with warnings.catch_warnings(), np.errstate(divide="ignore", invalid="ignore"):
        warnings.simplefilter("ignore",RuntimeWarning)
        for t in range(80,n):
            old=a.bars[t-5:t]
            prior=cl[t-1]
            r=cl[t]/prior-1
            base=np.nanmedian(vo[t-80:t:8],axis=0)  # same slot, previous 10 observed days
            vr=vo[t]/base
            atr=np.nanmedian((hi[t-8:t]-lo[t-8:t])/cl[t-8:t],axis=0)
            liq=np.nanmedian(vo[t-40:t]*cl[t-40:t],axis=0)
            ok=np.isfinite(a.bars[t]).all(1)&np.isfinite(old).all((0,2))&np.isfinite(vr)&(atr>.001)&(liq>=1e6)
            if ok.sum()<5:continue
            upper=np.max(hi[t-5:t],axis=0);lower=np.min(lo[t-5:t],axis=0)
            location=(cl[t]-lo[t])/np.maximum(hi[t]-lo[t],1e-8)
            breadth=np.mean(r[ok]>0)
            rel=(r-np.median(r[ok]))/np.maximum(atr,.002)
            surprise=np.clip(np.log(np.maximum(vr,1)),0,3)
            scores["breakout"][t]=np.where((cl[t]>upper)&(location>.65)&(vr>1.3)&(breadth>.35), (cl[t]/upper-1)/atr+surprise,0)
            scores["recovery"][t]=np.where((lo[t]<lower)&(cl[t]>lower)&(location>.65)&(vr>1.3), (cl[t]/lower-1)/atr+surprise,0)
            scores["relative_impulse"][t]=np.where((r>0)&(location>.65)&(vr>1.3)&(breadth>.35), rel+surprise,0)
            valid[t]=ok
    return scores,valid


def run(a):
    scores,valid=signals(a)
    months=np.array([t.strftime("%Y-%m") for t in a.clock])
    configs=list(product(scores,(2,4,6),((.006,.015),(.012,.03)),(.6,1.3)))
    schedules={h:schedule(a,h) for h in (2,4,6)}
    for month in sorted(set(months)&{f"2026-{i:02}" for i in range(1,9)}):
        prior=sorted(m for m in set(months) if m<month)[-3:]
        if len(prior)<3:continue
        vs=[np.flatnonzero(months==v) for v in prior]
        test=np.flatnonzero(months==month)
        candidates=[]
        for kind,h,(stop,target),th in configs:
            en,ex=schedules[h];s=scores[kind]
            rr=[replay_barriers(a,s,valid,en,ex,v,th,stop,target) for v in vs]
            if min(r["trades"] for r in rr)<8:continue
            value=min(r["net"]-.5*r["drawdown"] for r in rr)
            candidates.append((value,(kind,h,stop,target,th),rr))
        row={"month":month,"validation_months":prior,"tested":len(configs),"eligible":len(candidates),"chosen":None}
        if candidates:
            value,recipe,rr=max(candidates,key=lambda x:x[0])
            k,h,stop,target,th=recipe;en,ex=schedules[h]
            net=replay_barriers(a,scores[k],valid,en,ex,test,th,stop,target)
            stress=replay_barriers(a,scores[k],valid,en,ex,test,th,stop,target,2)
            row["best_active"]={"recipe":recipe,"score":value,"validation":rr,"test":net,"stress":stress}
            if value>0:row.update(chosen=recipe,test=net,stress=stress)
        if row["chosen"] is None:row.update(test={"net":0.,"drawdown":0.,"trades":0},stress={"net":0.,"drawdown":0.,"trades":0})
        row["target_reached"]=bool(row["test"]["net"]>=TARGET)
        yield row


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("archive",type=Path);parser.add_argument("--output",type=Path,required=True)
    arg=parser.parse_args();a=load(arg.archive)
    with arg.output.open("w") as f:
        f.write(json.dumps({"archive_sha256":a.hashes,"symbols":a.symbols,"research_only":True})+"\n")
        for row in run(a):
            f.write(json.dumps(row)+"\n");f.flush()
            print(row["month"],row["chosen"],round(row["test"]["net"]*100,3),flush=True)

if __name__=="__main__":main()
