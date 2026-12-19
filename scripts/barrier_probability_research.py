"""Research-only probabilistic return model, with outcomes and costs aligned to barrier execution."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
from sklearn.pipeline import make_pipeline
from research_cycle import load,features,schedule,BUY,SELL,TARGET
from barrier_research import barrier_labels,replay_barriers


def expected_scores(x,y,valid,train):
    """Estimate probability of loss/flat/win, times class payoff fitted only on past."""
    mask=valid & train[:,None] & np.isfinite(y)
    ret=y[mask]
    if ret.size<100:return np.full(y.shape,np.nan)
    classes=np.digitize(ret,[-(BUY+SELL),BUY+SELL])
    if len(np.unique(classes))!=3:return np.full(y.shape,np.nan)
    means=np.array([ret[classes==i].mean() for i in range(3)])
    model=make_pipeline(StandardScaler(),LogisticRegression(C=.05,max_iter=150))
    model.fit(x[mask],classes)
    scores=np.full(y.shape,np.nan)
    scores[valid]=model.predict_proba(x[valid])@means-(BUY+SELL)
    return scores


def run(a):
    x,valid,_=features(a)
    months=np.array([d.strftime("%Y-%m") for d in a.clock])
    configs=[]
    for h in (2,4,6):
        en,ex=schedule(a,h)
        for stop,target in ((.006,.015),(.012,.03)):
            y=barrier_labels(a,en,ex,stop,target)
            configs.append((h,stop,target,en,ex,y))
    for month in sorted(set(months)&{f"2026-{i:02}" for i in range(1,9)}):
        prior=sorted(m for m in set(months) if m<month)[-2:]
        val=[np.flatnonzero(months==v) for v in prior]
        test=np.flatnonzero(months==month)
        candidates=[]
        for h,stop,target,en,ex,y in configs:
            train=(months<prior[0])&(ex>=0)
            ids=np.flatnonzero(train);train[ids]&=months[ex[ids]]<prior[0]
            s=expected_scores(x,y,valid,train)
            for th in (.0005,.0015,.003):
                rs=[replay_barriers(a,s,valid,en,ex,v,th,stop,target) for v in val]
                if min(r["trades"] for r in rs)<12:continue
                q=min(r["net"]-.5*r["drawdown"] for r in rs)
                candidates.append((q,(h,stop,target,th),s,en,ex,rs))
        row={"month":month,"validation_months":prior,"tested":18,"eligible":len(candidates),"chosen":None}
        if candidates:
            q,recipe,s,en,ex,rs=max(candidates,key=lambda x:x[0])
            _,stop,target,th=recipe
            r=replay_barriers(a,s,valid,en,ex,test,th,stop,target)
            stress=replay_barriers(a,s,valid,en,ex,test,th,stop,target,2)
            row["best_active"]={"recipe":recipe,"score":q,"validation":rs,"test":r,"stress":stress}
            if q>0:row.update(chosen=recipe,test=r,stress=stress)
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
