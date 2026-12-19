"""Default schedules for the durable scheduler.

Kept outside the market package so that the scheduler core has no dependency on
domain code; callbacks resolve their services lazily.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from .scheduler import ScheduleSpec


def market_schedules() -> list[ScheduleSpec]:
    def refresh_market() -> dict[str, Any]:
        from .jobs import get_job_manager
        from .market.auto_refresh import should_refresh_market

        if not should_refresh_market():
            return {"skipped": "market fresh enough"}
        job = get_job_manager().submit("market_discovery", {"trigger": "schedule"}, priority=50)
        return {"job_id": job["job_id"]}

    def refresh_history() -> dict[str, Any]:
        from .jobs import get_job_manager
        from .market.auto_refresh import pending_bar_sync

        plan = pending_bar_sync()
        if plan is None:
            return {"skipped": "no gaps to sync"}
        job = get_job_manager().submit("data_sync", plan, priority=60)
        return {"job_id": job["job_id"]}

    from .services.ai_news import scheduled, scheduled_settle
    return [
        ScheduleSpec(name="ai_news_settle", interval=timedelta(minutes=5), callback=scheduled_settle,
                     description="Исполнение виртуальных заявок AI"),
        ScheduleSpec(name="ai_news_scan", interval=timedelta(hours=1), callback=scheduled,
                     description="Мониторинг AI (по настройке пользователя)"),
        ScheduleSpec(
            name="market_discovery",
            interval=timedelta(minutes=30),
            callback=refresh_market,
            description="Обновление справочника инструментов MOEX",
        ),
        ScheduleSpec(
            name="bar_incremental_sync",
            interval=timedelta(minutes=5),
            callback=refresh_history,
            description="Инкрементальная догрузка свечей после закрытия бара",
        ),
    ]
