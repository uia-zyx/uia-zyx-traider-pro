"""Historical margin sensitivity: long-only, one position, no real orders."""
from __future__ import annotations
import argparse
import json
from itertools import product
from pathlib import Path
import numpy as np
from research_cycle import load, schedule, BUY, SELL, CAP
from event_impulse_research import signals


def replay(a, score, valid, en, ex, indices, threshold, stop, target, leverage,
           annual_rate=.25, maintenance=.15, cost_multiplier=1., capital=1e6):
    """Cash may be negative (debt); accrual uses elapsed time, low tests margin.
    A gap fills at open, and stop/liquidation takes priority over target.
    Capacity uses observed bar volume as a proxy; no guarantee of fill.
    """
    if leverage not in range(1,6) or not 0 <= annual_rate <= 2 or not 0 < maintenance < 1:
        raise ValueError("invalid margin scenario")
    cash=peak=float(capital); qty=0; j=-1; queued=None; due=-1
    entry=last=0.; fees=interest=dd=0.; fills=liquidations=0; force=False
    buy=BUY*cost_multiplier; sell=SELL*cost_multiplier
    prev=None
    for t in indices:
        now=a.clock[t]
        if prev is not None and cash<0:
            fee=-cash*annual_rate*(now-prev).total_seconds()/(365*86400)
            cash-=fee;interest+=fee
        prev=now
        used=0
        if queued and t==queued[0]:
            _,j,due=queued;queued=None
            op,hi,lo,cl,vol=a.bars[t,j]
            if np.isfinite(a.bars[t,j]).all() and cash>0:
                lot=a.lots[j]
                # Initial margin and fee both funded by equity; no extra leverage on fees.
                exposure=cash/(1/leverage+buy)
                qty=int(min(exposure/op,CAP*vol)//lot)*lot
                if qty:
                    entry=last=op; cost=qty*op*buy
                    cash-=qty*op+cost; fees+=cost;fills+=1;used=qty
        if qty and np.isfinite(a.bars[t,j]).all():
            op,hi,lo,cl,vol=a.bars[t,j]
            last=cl
            margin_price=(-cash)/(qty*(1-maintenance)) if cash<0 else 0
            sl=entry*(1-stop); tp=entry*(1+target)
            trigger=max(sl,margin_price)
            price=None
            if force or op<=trigger:
                price=op
            elif lo<=trigger:
                price=trigger
            elif hi>=tp:
                price=tp
            elif t>=due:
                price=cl
            floor=op if op<=trigger or force else min(cl,lo)
            if price is not None and (force or op<=trigger or lo<=trigger):
                capacity=int(max(0,CAP*vol-used)//a.lots[j])*a.lots[j]
                if capacity>=qty: floor=price
            worst=cash+qty*floor*(1-sell)
            dd=max(dd,1-worst/peak)
            if price is not None:
                is_margin=cash<0 and (force or op<=margin_price or (lo<=margin_price and margin_price>=sl))
                if is_margin and not force:liquidations+=1
                lot=a.lots[j]
                done=min(qty,int(max(0,CAP*vol-used)//lot)*lot)
                if done:
                    expense=done*price*sell;cash+=done*price-expense
                    fees+=expense; fills+=1;qty-=done
                force=bool(qty)
        elif qty and t>=due:
            force=True
        marked=cash+qty*last*(1-sell)
        peak=max(peak,marked);dd=max(dd,1-marked/peak)
        if not qty and cash>0 and en[t]>=0 and 0<=ex[t]<=indices[-1]:
            candidates=np.flatnonzero(valid[t]&np.isfinite(score[t])&(score[t]>threshold))
            if len(candidates):queued=(en[t],int(candidates[np.argmax(score[t,candidates])]),ex[t])
    return dict(net=(cash+qty*last*(1-sell))/capital-1,drawdown=dd,fees=fees,
                interest=interest,fills=fills,liquidations=liquidations,unclosed=int(qty))


def run(a):
    scores,valid=signals(a)
    # Alternative signals use only bars completed at decision time.
    _,hi,lo,cl,_=a.bars.transpose(2,0,1)
    for k in ("momentum","mean_reversion","relative_strength"):
        scores[k]=np.full_like(cl,np.nan)
    import warnings
    with warnings.catch_warnings(), np.errstate(divide="ignore",invalid="ignore"):
        warnings.simplefilter("ignore",RuntimeWarning)
        for t in range(80,len(cl)):
            atr=np.maximum(np.nanmedian((hi[t-8:t]-lo[t-8:t])/cl[t-8:t],axis=0),.002)
            r=cl[t]/cl[t-3]-1
            r1=cl[t]/cl[t-1]-1
            scores["momentum"][t]=r/atr
            scores["mean_reversion"][t]=-r/atr
            scores["relative_strength"][t]=(r1-np.nanmedian(r1))/atr
    months=np.array([t.strftime("%Y-%m") for t in a.clock])
    configs=list(product(scores,(2,4,6),((.006,.015),(.012,.03)),(.6,1.3)))
    schedules={h:schedule(a,h) for h in (2,4,6)}
    output=[]
    for factor in range(1,6):
        rows=[]
        for month in sorted(set(months)&{f"2026-{i:02}" for i in range(1,9)}):
            prior=sorted(m for m in set(months) if m<month)[-3:]
            if len(prior)<3:continue
            val=[np.flatnonzero(months==v) for v in prior]
            test=np.flatnonzero(months==month)
            candidates=[]
            for kind,h,(stop,target),th in configs:
                en,ex=schedules[h]
                rr=[replay(a,scores[kind],valid,en,ex,v,th,stop,target,factor) for v in val]
                if min(r["fills"] for r in rr)<8 or any(r["unclosed"] for r in rr):continue
                q=min(r["net"]-.5*r["drawdown"] for r in rr)
                candidates.append((q,(kind,h,stop,target,th)))
            row=dict(month=month,eligible=len(candidates),chosen=None,net=0.,drawdown=0.,fees=0.,interest=0.,fills=0,liquidations=0,unclosed=0)
            if candidates:
                q,recipe=max(candidates,key=lambda x:x[0])
                k,h,stop,target,th=recipe;en,ex=schedules[h]
                diagnostic=replay(a,scores[k],valid,en,ex,test,th,stop,target,factor)
                stress=replay(a,scores[k],valid,en,ex,test,th,stop,target,factor,cost_multiplier=2.)
                row["best_active"]=dict(recipe=recipe,validation_score=q,test=diagnostic,stress=stress)
                if q>0:
                    row.update(diagnostic,chosen=recipe)
                    row["stress"]=stress
            rows.append(row)
        active=[r.get("best_active",{}).get("test",r) for r in rows]
        output.append(dict(leverage=factor,months=rows,
            diagnostic_net=float(np.prod([1+r["net"] for r in active])-1),
            diagnostic_drawdown=max(r["drawdown"] for r in active),
            diagnostic_fills=sum(r["fills"] for r in active),
            diagnostic_interest=sum(r["interest"] for r in active),
            diagnostic_liquidations=sum(r["liquidations"] for r in active),
            net=float(np.prod([1+r["net"] for r in rows])-1),
            stress_net=float(np.prod([1+r.get("stress",r)["net"] for r in rows])-1),
            max_drawdown=max(r["drawdown"] for r in rows),fills=sum(r["fills"] for r in rows),
            interest=sum(r["interest"] for r in rows),liquidations=sum(r["liquidations"] for r in rows),
            target_months=sum(r["net"]>=.1 for r in rows)))
        print(factor,output[-1]["net"],flush=True)
    return dict(research_only=True,period="2026-01—2026-08",symbols=a.symbols,archive_sha256=a.hashes,
                annual_rate=.25,maintenance=.15,initial_capital=1e6,results=output)


if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("archive",type=Path);p.add_argument("--output",type=Path,required=True)
    args=p.parse_args();args.output.write_text(json.dumps(run(load(args.archive)),ensure_ascii=False,indent=2,default=lambda v: v.item())+"\n")
