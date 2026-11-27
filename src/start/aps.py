"""独立调度器 CLI 入口（``cli.py aps``）。"""

from __future__ import annotations

from apscheduler.schedulers.blocking import BlockingScheduler
from loguru import logger

from src.config.config import settings
from src.model.base import ensure_database_ready
from src.scheduler.registry import bootstrap_plugins
from src.scheduler.runtime import (
    BOOTSTRAP_ERROR_RETRY_SECONDS,
    BOOTSTRAP_RETRY_GRACE_SECONDS,
    _bootstrap_gfriends_filetree_refresh,
    _bootstrap_movie_similarity_index,
    _BootstrapJobRunner,
    _schedule_bootstrap_job,
    build_scheduler,
    prepare_scheduler_runtime,
    start_embedded_scheduler,
    stop_embedded_scheduler,
)
from src.service.system.job_service import (
    enqueue_scheduled_job,
    get_job_cron_setting,
    resolve_job_cron_expr,
    run_job,
    submit_manual_job,
)

__all__ = [
    "BOOTSTRAP_ERROR_RETRY_SECONDS",
    "BOOTSTRAP_RETRY_GRACE_SECONDS",
    "_BootstrapJobRunner",
    "_bootstrap_gfriends_filetree_refresh",
    "_bootstrap_movie_similarity_index",
    "_schedule_bootstrap_job",
    "aps",
    "build_scheduler",
    "enqueue_scheduled_job",
    "get_job_cron_setting",
    "resolve_job_cron_expr",
    "run_job",
    "start_embedded_scheduler",
    "stop_embedded_scheduler",
    "submit_manual_job",
]


def aps():
    if not settings.scheduler.enabled:
        logger.info("Scheduler is disabled by configuration")
        return
    database = ensure_database_ready()
    bootstrap_plugins()
    logger.info("Scheduler runtime database ready {}", type(database).__name__)
    scheduler, _worker = prepare_scheduler_runtime(BlockingScheduler)
    scheduler.start()
