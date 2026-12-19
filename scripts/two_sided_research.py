"""Hypothetical unlevered long/short daily diagnostic.

Short availability and actual borrow rates are unknown. This is not a
deployable strategy; cost and borrow-rate stress are explicitly assumed.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from daily_horizon_research import load_daily, schedule_days, scores_for
from research_cycle import Archive, BUY, SELL, CAP, TARGET, features


def replay(a,scores,valid,ent,ext,indices,k,threshold,borrow_rate=.20,cost_multiplier=1,capital=1e6):
    """Fully collateralised short, no leverage, actual lot and volume proxy.

    Cash includes short sale proceeds, but those proceeds cannot finance new
    positions. No new portfolio is opened until the previous one is flat.
    Borrow accrues for each observed day held, plus calendar gaps; at least
    one day per short entry. Rate is an assumption, not a broker quotation.
    """
    cash=float(capital);peak=cash;dd=fees=turnover=borrow=0.;fills=0
    position=np.zeros(len(a.symbols),int);last=np.zeros(len(a.symbols))
    flows=np.zeros(len(a.symbols))
    due=-1;queue=None;exposure=[];short_entries=0;long_entries=0
    buy=BUY*cost_multiplier;sell=SELL*cost_multiplier
    for t in range(int(indices[0]),int(indices[-1])+1):
        op,hi,lo,cl,vol=a.bars[t].T
        available=np.isfinite(a.bars[t]).all(1)
        used=np.zeros(len(a.symbols),int)
        old_short=np.maximum(-position,0)
        if queue is not None and queue[0]==t:
            _,due,chosen,side,prior_volume=queue
            budget=cash/len(chosen)
            for j,s,pv in zip(chosen,side,prior_volume,strict=True):
                if not available[j]:
                    continue
                lot=a.lots[j];fee_rate=buy if s>0 else sell
                q=int(min(budget/(op[j]*(1+fee_rate)),CAP*min(vol[j],pv))//lot)*lot
                if q<=0:
                    continue
                value=q*op[j];fee=value*fee_rate
                cash-=s*value+fee;fees+=fee;turnover+=value;fills+=1
                position[j]=s*q;last[j]=op[j];used[j]=q
                flows[j]-=s*value+fee
                if s<0:short_entries+=1
                else:long_entries+=1
            queue=None
        last=np.where(available,cl,last)
        # One day minimum, then actual calendar days since prior observation.
        days=max(1,(a.clock[t].date()-a.clock[t-1].date()).days) if t else 1
        new_short=np.maximum(-position,0)-old_short
        charges=(old_short*days+new_short)*last*borrow_rate/365
        flows-=charges
        holding_charge=float(charges.sum())
        cash-=holding_charge;fees+=holding_charge;borrow+=holding_charge
        nav=cash+float(position@last)
        # Conservative close-mark maintenance; liquidate if net collateral is depleted.
        if nav<=0:
            due=t
        exposure.append(float(abs(position)@last)/nav if nav>0 else 0)
        if due>=0 and t>=due:
            for j in np.flatnonzero((position!=0)&available):
                lot=a.lots[j];q=min(abs(position[j]),int(max(0,CAP*vol[j]-used[j])//lot)*lot)
                if q<=0:continue
                side=1 if position[j]>0 else -1
                value=q*cl[j];fee=value*(sell if side>0 else buy)
                cash+=side*value-fee;fees+=fee;turnover+=value;fills+=1;position[j]-=side*q
                flows[j]+=side*value-fee
            if not position.any():due=-1
        nav=cash+float(position@last);peak=max(peak,nav);dd=max(dd,1-nav/peak)
        if position.any() or queue is not None or cash<=0 or ent[t]<0 or ext[t]<0 or ext[t]>indices[-1]:
            continue
        eligible=np.flatnonzero(valid[t]&np.isfinite(scores[t])&(np.abs(scores[t])>threshold))
        if eligible.size:
            chosen=eligible[np.argsort(-np.abs(scores[t,eligible]),kind="stable")[:k]]
            side=np.sign(scores[t,chosen]).astype(int)
            queue=(ent[t],ext[t],chosen,side,vol[chosen])
    reserves=np.maximum(position,0)*last*sell+np.maximum(-position,0)*last*buy
    reserve=float(reserves.sum())
    flows+=position*last-reserves
    nav=cash+float(position@last)-reserve
    fees+=reserve;dd=max(dd,1-nav/peak)
    return dict(net=nav/capital-1,gross=(nav-capital+fees)/capital,drawdown=dd,fees=fees,borrow=borrow,
                trades=fills,turnover=turnover/capital,exposure=float(np.mean(exposure)),
                short_entries=short_entries,long_entries=long_entries,unclosed=int(abs(position).sum()),
                symbol_net={symbol:float(amount) for symbol,amount in zip(a.symbols,flows,strict=True) if amount})


def cycle(a):
    x,valid,_=features(a)
    from research_cycle import labels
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
                    for threshold in (.003,.006,.012):
                        rs=[replay(a,s,valid,ent,ext,v,k,threshold) for v in vals]
                        if min(r["trades"] for r in rs)<2:
                            continue
                        value=min(r["net"]-.25*r["drawdown"] for r in rs)
                        candidates.append((value,(kind,h,k,threshold),s,ent,ext,rs))
        best=max(candidates,key=lambda c:c[0],default=None)
        row=dict(month=month,validation_months=prior,eligible_recipes=len(candidates),tested_recipes=108,chosen=None)
        if best:
            value,recipe,s,ent,ext,rs=best;_,_,k,threshold=recipe
            result=replay(a,s,valid,ent,ext,test,k,threshold)
            row["best_active"]=dict(recipe=recipe,validation=rs,score=value,test=result)
            if value>0:
                row["chosen"]=recipe;row["test"]=result
                row["stress"]=replay(a,s,valid,ent,ext,test,k,threshold,borrow_rate=.40,cost_multiplier=2)
        if row["chosen"] is None:
            row["test"]=dict(net=0.,drawdown=0.,trades=0,turnover=0.,gross=0.,fees=0.,borrow=0.,exposure=0.,unclosed=0,short_entries=0,long_entries=0)
            row["stress"]=row["test"].copy()
        row["target_reached"]=bool(row["test"]["net"]>=TARGET)
        yield row


def main():
    p=argparse.ArgumentParser();p.add_argument("archive",type=Path)
    p.add_argument("--output",type=Path,required=True);args=p.parse_args()
    a=load_daily(args.archive)
    with args.output.open("w") as f:
        print(json.dumps(dict(daily_sha256=a.hashes,symbols=len(a.symbols),buy=BUY,sell=SELL,
            assumed_borrow_rate=.20,stress_borrow_rate=.40,validation_months=3,
            diagnostic="hypothetical short availability; not deployable")),file=f,flush=True)
        for row in cycle(a):
            print(json.dumps(row),file=f,flush=True)
            print(row["month"],row["chosen"],row["test"]["net"],flush=True)


if __name__=="__main__":
    main()
