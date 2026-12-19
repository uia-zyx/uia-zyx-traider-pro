"""News-agent monitor, settings and paper-only research entry points."""
from fastapi import APIRouter

from ..jobs import get_job_manager, register_handler
from ..services import ai_news as svc

router = APIRouter(prefix="/api/v1/ai", tags=["ai-news"])
register_handler("ai_news_scan", svc.scan)


@router.get("/status", summary="Состояние команды AI")
def status() -> dict:
    manager=get_job_manager()
    jobs,_=manager.list(kind="ai_news_scan",limit=10)
    latest=next((j.get("result") for j in jobs if j["status"]=="succeeded"),None)
    return {"config":svc.config().model_dump(),"provider":svc.provider(),"agents":svc.AGENTS,
            "jobs":jobs,"latest":latest,"live_trading":False}


@router.post("/settings", summary="Настроить мониторинг и виртуальные заявки")
def settings(payload: svc.AiNewsConfig) -> dict:
    return svc.save_config(payload).model_dump()


@router.post("/scan",status_code=202,summary="Запустить команду анализа")
def scan() -> dict:
    return svc.enqueue()
