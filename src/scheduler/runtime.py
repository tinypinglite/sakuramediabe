"""APScheduler 与任务队列 worker 的运行时装配（供 FastAPI 内嵌和独立 CLI 入口复用）。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import BaseScheduler
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from loguru import logger

from src.common.runtime_time import (
    get_runtime_timezone,
    get_runtime_timezone_name,
    runtime_now,
)
from src.config.config import settings
from src.config.optional_services import (
    job_disabled_reason,
    movie_similarity_enabled,
)
from src.model.base import ensure_database_ready
from src.scheduler.registry import (
    JOB_REGISTRY,
    JOB_REGISTRY_BY_KEY,
)
from src.scheduler.worker import TaskWorker
from src.service.system import task_queue_service, telemetry_service
from src.service.system.activity.task_text import resolve_job_task_name
from src.service.system.job_service import (
    enqueue_scheduled_job,
    get_job_cron_setting,
    resolve_job_cron_expr,
)
from src.service.system.language_service import task_language_scope


def _schedule_bootstrap_job(
    scheduler: BaseScheduler,
    job_key: str,
    *,
    job_id: str,
    params: dict[str, Any] | None = None,
) -> None:
    """把一次性引导任务挂成立刻入队的 date job；同 key 已有活跃任务时按 skip 忽略。"""
    job_def = JOB_REGISTRY_BY_KEY.get(job_key)
    if job_def is None:
        logger.warning("引导任务未在注册表中，跳过 job_key={}", job_key)
        return

    def _enqueue_bootstrap() -> None:
        try:
            ensure_database_ready()
            with task_language_scope():
                task_queue_service.enqueue(
                    task_key=job_def.task_key,
                    task_name=resolve_job_task_name(job_def),
                    trigger_type="startup",
                    params=params,
                    conflict="skip",
                )
        except Exception:
            logger.exception("Bootstrap job enqueue failed job_key={}", job_def.task_key)

    scheduler.add_job(
        _enqueue_bootstrap,
        trigger="date",
        id=job_id,
        replace_existing=True,
        misfire_grace_time=None,
    )


def _bootstrap_gfriends_filetree_refresh(scheduler: BaseScheduler) -> None:
    """首次部署/缓存缺失时的引导：立刻拉一次 GFriends Filetree 到 disk cache。"""
    try:
        cache_path = Path(settings.metadata.gfriends_filetree_cache_path).expanduser()
        if cache_path.exists():
            age_seconds = time.time() - cache_path.stat().st_mtime
            ttl_seconds = max(settings.metadata.gfriends_filetree_cache_ttl_hours, 1) * 3600
            if age_seconds <= ttl_seconds:
                return

        logger.info("首次部署检测：GFriends Filetree 缓存缺失或过期，安排一次预热拉取")
        _schedule_bootstrap_job(
            scheduler,
            "gfriends_filetree_refresh",
            job_id="bootstrap_gfriends_filetree_refresh",
            params={"force": False},
        )
    except Exception:
        logger.exception("Skip bootstrap gfriends filetree refresh due to unexpected error")


def _bootstrap_movie_similarity_index(scheduler: BaseScheduler) -> None:
    """相似度 alias 缺失时立刻安排首次构建，不阻塞 APS 启动。"""
    if not movie_similarity_enabled():
        return
    try:
        from src.service.discovery.qdrant_movie_similarity_store import (
            MovieSimilarityIndexError,
            get_qdrant_movie_similarity_store,
        )

        try:
            if get_qdrant_movie_similarity_store().is_ready():
                return
        except MovieSimilarityIndexError as exc:
            logger.warning("检查影片相似度索引失败，仍安排启动构建 detail={}", exc)

        logger.info("影片相似度索引尚未就绪，安排一次启动构建")
        _schedule_bootstrap_job(
            scheduler,
            "movie_similarity_recompute",
            job_id="bootstrap_movie_similarity_index",
        )
    except Exception:
        logger.exception("Skip bootstrap movie similarity index due to unexpected error")


def build_scheduler(
    scheduler_cls: type[BaseScheduler] = BlockingScheduler,
) -> BaseScheduler:
    timezone = get_runtime_timezone()
    scheduler = scheduler_cls(
        executors={"default": ThreadPoolExecutor(4)},
        job_defaults={"coalesce": True, "max_instances": 1},
        timezone=timezone,
    )
    for job_def in JOB_REGISTRY:
        if job_def.manual_only or job_disabled_reason(job_def.task_key):
            continue
        cron_expr = resolve_job_cron_expr(job_def)
        scheduler.add_job(
            enqueue_scheduled_job,
            args=[job_def],
            trigger=CronTrigger.from_crontab(cron_expr, timezone=timezone),
            id=job_def.task_key,
            replace_existing=True,
        )
    if telemetry_service.is_enabled():
        scheduler.add_job(
            telemetry_service.report,
            trigger="interval",
            hours=1,
            id="telemetry_heartbeat",
            next_run_time=runtime_now(),
            misfire_grace_time=None,
            replace_existing=True,
        )
    return scheduler


def prepare_scheduler_runtime(
    scheduler_cls: type[BaseScheduler],
) -> tuple[BaseScheduler, TaskWorker]:
    # 先启动 worker 回收旧进程遗留的 running 行，再挂引导任务，避免被历史残留阻塞。
    worker = TaskWorker()
    worker.start()
    scheduler = build_scheduler(scheduler_cls=scheduler_cls)
    _bootstrap_gfriends_filetree_refresh(scheduler)
    _bootstrap_movie_similarity_index(scheduler)
    cron_info = " ".join(
        f"{get_job_cron_setting(j)}={resolve_job_cron_expr(j)}"
        for j in JOB_REGISTRY
        if not j.manual_only
    )
    logger.info(
        "Starting scheduler runtime_timezone={} {}",
        get_runtime_timezone_name(),
        cron_info,
    )
    return scheduler, worker


def start_embedded_scheduler() -> tuple[BaseScheduler, TaskWorker] | None:
    if not settings.scheduler.enabled:
        return None
    scheduler, worker = prepare_scheduler_runtime(BackgroundScheduler)
    scheduler.start()
    return scheduler, worker


def stop_embedded_scheduler(runtime: tuple[BaseScheduler, TaskWorker] | None) -> None:
    if runtime is None:
        return
    scheduler, worker = runtime
    worker.stop()
    scheduler.shutdown(wait=False)
