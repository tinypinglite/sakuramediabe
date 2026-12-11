"""独立调度器 CLI 入口（``python -m src.start.commands aps``）。"""

from __future__ import annotations

from apscheduler.schedulers.blocking import BlockingScheduler
from loguru import logger

from src.config.config import settings
from src.model.base import ensure_database_ready
from src.scheduler.registry import bootstrap_plugins
from src.scheduler.runtime import prepare_scheduler_runtime


def aps():
    if not settings.scheduler.enabled:
        logger.info("Scheduler is disabled by configuration")
        return
    database = ensure_database_ready()
    bootstrap_plugins()
    logger.info("Scheduler runtime database ready {}", type(database).__name__)
    scheduler, _worker = prepare_scheduler_runtime(BlockingScheduler)
    scheduler.start()
