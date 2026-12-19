"""News-agent monitor, settings and paper-only research entry points."""
import json
from fastapi import APIRouter
from ..db import get_databases

from ..jobs import get_job_manager, register_handler
from ..services import ai_news as svc, bcs_read
from ..services.ai_council import ROLES, portfolio_snapshot

router = APIRouter(prefix="/api/v1/ai", tags=["ai-news"])
register_handler("ai_news_scan", svc.scan)


@router.get("/status", summary="Состояние команды AI")
def status() -> dict:
    manager=get_job_manager()
    cfg=svc.config()
    jobs,_=manager.list(kind="ai_news_scan",limit=100)
    jobs=[j for j in jobs if (j.get("request") or {}).get("account",(j.get("result") or {}).get("account","paper"))==cfg.account][:10]
    latest=next((j.get("result") for j in jobs if j["status"]=="succeeded"),None)
    current=jobs[0] if jobs else None
    discussion=[]
    if current:
        rows=get_databases().jobs.query_all("SELECT payload FROM job_events WHERE job_id=? AND event_type='ai_discussion' ORDER BY seq LIMIT 12",(current["job_id"],))
        discussion=[json.loads(r["payload"]) for r in rows]
        if not discussion and current.get("result"):discussion=current["result"].get("discussion",[])
    return {"config":cfg.model_dump(),"provider":svc.provider(),"agents":ROLES,
            "jobs":jobs,"latest":latest,"discussion":discussion,"current_job_id":current["job_id"] if current else None,
            "portfolio":bcs_read.snapshot() if cfg.account=="bcs" else portfolio_snapshot(),
            "bcs":{"configured":bcs_read.configured(),"live_trading":False},"live_trading":False}


@router.post("/settings", summary="Настроить мониторинг и виртуальные заявки")
def settings(payload: svc.AiNewsConfig) -> dict:
    return svc.save_config(payload).model_dump()


@router.post("/scan",status_code=202,summary="Запустить команду анализа")
def scan() -> dict:
    return svc.enqueue()


@router.post("/bcs/refresh", summary="Обновить портфель БКС для совета")
def refresh_bcs() -> dict:
    return bcs_read.snapshot(refresh=True)
