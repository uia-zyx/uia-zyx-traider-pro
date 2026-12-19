"""News-agent team. External text is untrusted; only the local OMS may trade.

OpenAI Responses-compatible endpoint, configured on the server. No secret or account identifier is sent to the model; only relative portfolio exposure.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from datetime import datetime, timedelta, UTC
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ..config import get_settings
from ..db import get_databases
from ..errors import BusyError, ProviderUnavailableError, ValidationError, TraiderError
from ..jobs import JobContext, get_job_manager
from ..timeutil import utc_now, to_iso

LOCK = threading.RLock()
SCAN_LOCK = threading.Lock()
SOURCE = "ai_news"
BATCH = 6



class AiNewsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: Literal["paper", "bcs"] = "paper"
    monitoring: bool = False
    paper: bool = False
    all_market: bool = False
    tickers: list[str] = Field(default_factory=list, max_length=50)
    max_order_rub: int = Field(default=25000, ge=1000, le=100000)


def _path() -> Path:
    return get_settings().data_dir / "ai-news.json"


def config() -> AiNewsConfig:
    with LOCK:
        p = _path()
        if not p.exists():
            return AiNewsConfig()
        return AiNewsConfig.model_validate_json(p.read_text(encoding="utf-8"))


def save_config(value: AiNewsConfig) -> AiNewsConfig:
    tickers = list(dict.fromkeys(t.strip().upper() for t in value.tickers if t.strip()))
    if any(not re.fullmatch(r"[A-Z0-9._-]{1,24}", t) for t in tickers):
        raise ValidationError("Некорректный тикер")
    if value.monitoring and not (value.all_market or tickers):
        raise ValidationError("Выберите бумаги или весь рынок")
    if value.paper and value.account != "paper":
        raise ValidationError("Автоматические заявки БКС не разрешены")
    if value.paper and not value.monitoring:
        raise ValidationError("Для автоматических заявок включите мониторинг")
    value = value.model_copy(update={"tickers": tickers})
    with LOCK:
        if config().account != value.account and any(j["kind"]=="ai_news_scan" for j in get_job_manager().active()):
            raise BusyError("Дождитесь завершения совета перед сменой счёта")
        path = _path()
        temp = path.with_suffix(".tmp")
        temp.write_text(value.model_dump_json(), encoding="utf-8")
        temp.replace(path)
        if not value.paper:
            cancel_pending()
    return value


def provider() -> dict:
    return {"configured": bool(os.environ.get("OPENAI_API_KEY", "").strip()),
            "model": os.environ.get("TRAIDER_AI_MODEL", "gpt-6.3-astra"),
            "endpoint": "OpenAI Responses"}


def _request(payload: dict) -> dict:
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise ProviderUnavailableError("Задайте OPENAI_API_KEY на сервере")
    # Custom endpoints are operator configuration only, never supplied by a news
    # page, API client payload or the model. HTTPS except loopback local gateway.
    base = os.environ.get("TRAIDER_AI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    url = urlparse(base)
    if (url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("localhost","127.0.0.1","::1"))) or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValidationError("Некорректный адрес LLM API")
    try:
        with httpx.Client(timeout=httpx.Timeout(120, connect=10), follow_redirects=False) as client:
            response = client.post(base + "/responses", headers={"Authorization": f"Bearer {key}"},
                json={"model": provider()["model"], "store": False, **payload})
            response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, ValueError):
        # Never surface provider response bodies containing secrets or input.
        raise ProviderUnavailableError("LLM API недоступен или запрос отклонён") from None
    if not isinstance(data, dict) or data.get("status") != "completed":
        raise ProviderUnavailableError("LLM API не завершил ответ")
    return data


def decode_output(data: dict) -> tuple[str, list[dict]]:
    texts, citations = [], {}
    for item in data.get("output", []):
        if item.get("type") != "message":
            continue
        for content in item.get("content", []):
            if content.get("type") == "refusal":
                raise ProviderUnavailableError("Модель отказалась от анализа")
            if content.get("type") != "output_text":
                continue
            texts.append(content.get("text", ""))
            for a in content.get("annotations", []):
                if a.get("type") != "url_citation":
                    continue
                u = a.get("url", "")
                parsed = urlparse(u)
                if parsed.scheme in ("https","http") and parsed.hostname and not parsed.username and not parsed.password:
                    citations[u] = {"url": u, "title": str(a.get("title", ""))[:300]}
    text = "\n".join(texts).strip()
    if not text:
        raise ProviderUnavailableError("Модель не вернула текст")
    return text, list(citations.values())


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticker: str
    action: str
    confidence: float = Field(ge=0, le=1)
    event_at: str
    reason: str = Field(max_length=1000)
    evidence: list[str] = Field(max_length=8)


SCHEMA = {"type":"object","additionalProperties":False,"required":["decisions"],
    "properties":{"decisions":{"type":"array","items":{"type":"object","additionalProperties":False,
        "required":["ticker","action","confidence","event_at","reason","evidence"],
        "properties":{"ticker":{"type":"string"},"action":{"type":"string","enum":["buy","sell","hold"]},
            "confidence":{"type":"number"},"event_at":{"type":"string"},"reason":{"type":"string"},
            "evidence":{"type":"array","items":{"type":"string"}}}}}}}


def approved(d: Decision, tickers: set[str], sources: list[dict], now: datetime) -> bool:
    if d.ticker not in tickers or d.action not in ("buy","sell") or d.confidence < .8:
        return False
    try:
        moment = datetime.fromisoformat(d.event_at.replace("Z","+00:00"))
        if moment.tzinfo is None or not now-timedelta(hours=48) <= moment <= now:
            return False
    except (TypeError, ValueError):
        return False
    allowed = {s["url"] for s in sources}
    if not d.evidence or any(u not in allowed for u in d.evidence):
        return False
    # Two distinct cited hosts; this is a basic check, not proof of independence.
    domains = {urlparse(u).hostname.removeprefix("www.") for u in d.evidence if urlparse(u).hostname}
    return len(domains) >= 2


def market_rows(value: AiNewsConfig) -> list[dict]:
    from ..market.sync import TRADABLE_STATUSES
    rows = get_databases().market.query_all(
        "SELECT instrument_id,secid,name,lot_size,price_step,trading_status FROM instruments "
        "WHERE board='TQBR' AND currency='RUB' AND market='shares' ORDER BY secid")
    return [dict(r) for r in rows if r["trading_status"] in TRADABLE_STATUSES
        and (value.all_market or r["secid"] in value.tickers)]


def _paper_account():
    return get_databases().oms.query_one("SELECT account_id FROM accounts WHERE kind='paper' AND mode!='live' ORDER BY created_at LIMIT 1")


def cancel_pending():
    from ..oms.orders import cancel_order
    rows = get_databases().oms.query_all("SELECT order_id FROM orders WHERE source=? AND status IN ('new','validated','submitted','partially_filled')", (SOURCE,))
    for row in rows:
        try:
            cancel_order(row["order_id"], reason="AI-торговля остановлена",actor=SOURCE)
        except TraiderError:
            pass


def _bars(instrument_id: str):
    from ..datastore import BarStore
    now = utc_now()
    store = BarStore(get_settings().parquet_root)
    frame = store.read_bars(instrument_id,5,start_day=(now-timedelta(days=2)).date(),
                            end_day=now.date()+timedelta(days=1),cutoff=to_iso(now))
    return frame.to_dicts()


def eligible_fill(bar: dict, created: datetime, now: datetime, side: str, limit: Decimal) -> bool:
    return (created <= bar["ts"] and bar["ts"]+timedelta(minutes=5) <= now
        and bar["available_at"] <= now
        and (Decimal(str(bar["low"])) <= limit if side=="buy" else Decimal(str(bar["high"])) >= limit))


def settle_pending() -> list[dict]:
    from ..oms.orders import apply_fill, FillRequest, cancel_order
    from ..oms.risk import active_kill_switches
    if not config().paper:
        return []
    db=get_databases().oms
    rows=db.query_all("SELECT * FROM orders WHERE source=? AND status IN ('submitted','partially_filled') ORDER BY created_at",(SOURCE,))
    now=utc_now();result=[]
    for row in rows:
        if not _paper_account() or row["account_id"] != _paper_account()["account_id"] or active_kill_switches(row["account_id"]):
            cancel_order(row["order_id"],reason="Риск-стоп",actor=SOURCE)
            continue
        created=datetime.fromisoformat(row["created_at"].replace("Z","+00:00"))
        remaining=int(row["quantity"])-int(row["filled_quantity"])
        limit=Decimal(row["price"])
        market=get_databases().market.query_one("SELECT lot_size FROM instruments WHERE instrument_id=?",(row["instrument_id"],))
        if not market:continue
        lot=max(1,int(market["lot_size"]))
        # Fill once per completed candle, never use a candle beginning before order creation.
        already=db.query_all("SELECT executed_at FROM fills WHERE order_id=?",(row["order_id"],))
        seen={datetime.fromisoformat(r["executed_at"].replace("Z","+00:00")) for r in already}
        zone=ZoneInfo("Europe/Moscow")
        for bar in _bars(row["instrument_id"]):
            end=bar["ts"]+timedelta(minutes=5)
            if end in seen or end.astimezone(zone).date()!=created.astimezone(zone).date() or not eligible_fill(bar,created,now,row["side"],limit):
                continue
            quantity=min(remaining,int(float(bar["volume"])*.01)//lot*lot)
            if quantity<=0:continue
            if active_kill_switches(row["account_id"]):
                break
            try:
                fill=apply_fill(FillRequest(order_id=row["order_id"],quantity=quantity,price=limit,
                    expert=True,actor=SOURCE,executed_at=to_iso(end),simulated=True))
                result.append({"order_id":row["order_id"],"quantity":quantity,"status":fill.order.status})
            except TraiderError:
                break
            remaining-=quantity
            if remaining<=0:break
        if remaining>0 and now.astimezone(zone).date()>created.astimezone(zone).date():
            try:cancel_order(row["order_id"],reason="Истёк торговый день",actor=SOURCE)
            except TraiderError:pass
    return result


def make_order(d: Decision, row: dict, value: AiNewsConfig, *, target_weight: float | None = None) -> dict:
    from ..oms.orders import build_preview, create_order, CreateOrderRequest
    account=_paper_account()
    if not account:return {"status":"blocked","reason":"Нет виртуального счёта"}
    instrument=row["instrument_id"];account_id=account["account_id"]
    db=get_databases().oms
    # A paper strategy never consumes manual inventory or opens short positions.
    if db.query_one("SELECT order_id FROM orders WHERE account_id=? AND instrument_id=? AND status IN ('new','validated','submitted','partially_filled','unknown')",(account_id,instrument)):
        return {"status":"blocked","reason":"Есть активная заявка"}
    now=utc_now();bars=_bars(instrument)
    if not bars:return {"status":"blocked","reason":"Нет свежих свечей"}
    last=bars[-1]
    if now-last["ts"]>timedelta(minutes=20) or last["ts"]+timedelta(minutes=5)>now or last["available_at"]>now:
        return {"status":"blocked","reason":"Котировки устарели"}
    lot=max(1,int(row["lot_size"]));step=Decimal(row["price_step"])
    if step<=0:return {"status":"blocked","reason":"Нет шага цены"}
    price=(Decimal(str(last["close"]))/step).to_integral_value(rounding=ROUND_FLOOR if d.action=="buy" else ROUND_CEILING)*step
    if price<=0:return {"status":"blocked","reason":"Некорректная цена"}
    qty=int(Decimal(value.max_order_rub)/price)//lot*lot
    if target_weight is not None:
        from .ai_council import portfolio_snapshot
        snapshot=portfolio_snapshot()
        equity=Decimal(snapshot["book_equity"] or 0)
        if equity<=0:return {"status":"blocked","reason":"Нет оценки капитала"}
        position=next((p for p in snapshot["positions"] if p["ticker"]==row["secid"]),None)
        if position and position["mixed"]:return {"status":"blocked","reason":"Есть ручные сделки; позиция не принадлежит только AI"}
        current=Decimal(position["book_value"]) if position else Decimal(0)
        delta=equity*Decimal(str(target_weight))-current
        if d.action=="sell":delta=-delta
        qty=min(qty,int(max(delta,Decimal(0))/price)//lot*lot)
    if d.action=="sell":
        if db.query_one("SELECT f.fill_id FROM fills f JOIN orders o ON o.order_id=f.order_id WHERE o.source!=? AND f.account_id=? AND f.instrument_id=?", (SOURCE,account_id,instrument)):
            return {"status":"blocked","reason":"Есть ручные сделки по бумаге; принадлежность позиции неоднозначна"}
        owned=db.scalar("SELECT COALESCE(SUM(CASE WHEN f.side='buy' THEN f.quantity ELSE -f.quantity END),0) FROM fills f JOIN orders o ON o.order_id=f.order_id WHERE o.source=? AND f.account_id=? AND f.instrument_id=?",(SOURCE,account_id,instrument))
        actual=db.scalar("SELECT quantity FROM positions WHERE account_id=? AND instrument_id=?",(account_id,instrument))
        qty=min(qty,int(owned or 0),int(actual or 0))//lot*lot
    if qty<=0:return {"status":"blocked","reason":"Нет допустимого количества"}
    key=hashlib.sha256((instrument+d.action+now.date().isoformat()).encode()).hexdigest()[:32]
    client_id="ai-news-"+key
    if db.query_one("SELECT order_id FROM orders WHERE account_id=? AND client_order_id=?",(account_id,client_id)):
        return {"status":"blocked","reason":"Повторный сигнал за день"}
    preview=build_preview(account_id=account_id,instrument_id=instrument,side=d.action,quantity=qty,price=price)
    if not preview.allowed:return {"status":"blocked","reason":"; ".join(preview.reasons)}
    order=create_order(CreateOrderRequest(account_id=account_id,instrument_id=instrument,side=d.action,
        quantity=qty,price=price,client_order_id=client_id,preview_id=preview.preview_id,source=SOURCE))
    return {"status":order.status,"order_id":order.order_id,"quantity":order.quantity,"price":order.price}


def scan(ctx: JobContext) -> dict:
    if not SCAN_LOCK.acquire(blocking=False):
        raise BusyError("Новостной анализ уже выполняется")
    try:
        from .ai_council import deliberate, consensus, portfolio_snapshot
        value=config()
        if getattr(ctx,"request",{}).get("account","paper")!=value.account:
            raise ValidationError("Счёт совета изменился с момента постановки задачи")
        rows=market_rows(value)
        if not rows:raise ValidationError("Нет выбранных активных бумаг в справочнике MOEX")
        if value.account == "bcs":
            from .bcs_read import snapshot
            portfolio=snapshot(refresh=True)
            if not portfolio["available"]:
                raise ProviderUnavailableError(portfolio["reason"])
        else:
            portfolio=portfolio_snapshot()
        owned={p["ticker"] for p in portfolio["positions"] if p["ai_quantity"]>0 or value.account=="bcs"}
        # Always review some existing AI holdings, while reserving slots for new candidates.
        held=[r for r in rows if r["secid"] in owned]
        held_ids={r["secid"] for r in held}
        rotation=[r for r in rows if r["secid"] not in held_ids]
        previous,_=get_job_manager().list(kind="ai_news_scan",status="succeeded",limit=100)
        previous=[j for j in previous if (j.get("result") or {}).get("account","paper")==value.account]
        offset=int((previous[0].get("result") or {}).get("next_cursor",0)) if previous else 0
        # Rotate both held and new assets so an oversized portfolio does not starve.
        nheld=min(len(held),3 if rotation else BATCH)
        batch=[held[(offset+i)%len(held)] for i in range(nheld)]
        candidates=min(len(rotation),BATCH-len(batch))
        if rotation:batch += [rotation[(offset+i)%len(rotation)] for i in range(candidates)]
        next_cursor=offset+max(1,candidates)
        tickers={r["secid"] for r in batch}
        council=deliberate(ctx,batch,portfolio)
        ctx.check_cancelled();ctx.progress(.92,stage="execution",message="Проверка OMS и виртуальные заявки")
        decisions=council["plans"];sources=council["sources"];results=[];fills=[]
        valid_weights=sum(d.target_weight for d in decisions)<=1.000001
        with LOCK:
            current=config();unchanged=current==value
            if value.account=="paper" and current.account=="paper" and current.paper and unchanged:fills=settle_pending()
            sent=0
            for d in sorted(decisions,key=lambda d:(d.action!="sell",-d.confidence)):
                allowed,reason,votes=consensus(d,council["members"],sources,tickers,utc_now())
                if not valid_weights:allowed=False;reason="Сумма целевых долей превышает 100%"
                action={"status":"analysis","reason":"Только анализ"}
                if not allowed:action={"status":"blocked","reason":reason}
                elif not unchanged:action={"status":"blocked","reason":"Настройки изменились во время анализа"}
                elif value.account=="bcs":action={"status":"analysis","reason":"БКС: аналитическое предложение, отправка заявки недоступна"}
                elif current.paper and sent>=3:action={"status":"blocked","reason":"Лимит трёх заявок за цикл"}
                elif current.paper:
                    try:
                        ctx.check_cancelled()
                        action=make_order(d,next(r for r in batch if r["secid"]==d.ticker),current,target_weight=d.target_weight)
                        sent+=bool(action.get("order_id"))
                    except TraiderError as exc:
                        action={"status":"blocked","reason":exc.message}
                results.append({**d.model_dump(),"approved":allowed,"consensus_reason":reason,"votes":votes,"execution":action})
        return {"account":value.account,"news":council["news"],"sources":sources,"discussion":council["discussion"],"market":council["market"],"decisions":results,"fills":fills,
                "tickers":sorted(tickers),"total_tickers":len(rows),"next_cursor":next_cursor}
    finally:
        SCAN_LOCK.release()


def enqueue() -> dict:
    with LOCK:
        manager=get_job_manager()
        if any(j["kind"]=="ai_news_scan" for j in manager.active()):
            raise BusyError("Новостной анализ уже в очереди")
        if not provider()["configured"]:
            raise ProviderUnavailableError("Задайте OPENAI_API_KEY на сервере")
        value=config()
        if value.account=="bcs":
            from .bcs_read import configured
            if not configured():raise ProviderUnavailableError("Задайте BCS_REFRESH_TOKEN на сервере")
        return manager.submit("ai_news_scan",{"account":value.account},priority=100)


def scheduled() -> dict:
    if not config().monitoring or not provider()["configured"]:
        return {"skipped":"Мониторинг отключён"}
    try:
        return {"job_id":enqueue()["job_id"]}
    except BusyError:
        return {"skipped":"Анализ уже выполняется"}


def scheduled_settle() -> dict:
    with LOCK:
        return {"fills":settle_pending()}
