"""APScheduler 与任务队列 worker 的运行时装配（供 FastAPI 内嵌和独立 CLI 入口复用）。"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from threading import RLock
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
    is_job_schedule_disabled,
    register_job_scheduler_hooks,
    resolve_job_cron_expr,
)
from src.service.system.language_service import task_language_scope

_ACTIVE_SCHEDULER_LOCK = RLock()
_ACTIVE_SCHEDULER: BaseScheduler | None = None

BOOTSTRAP_ERROR_RETRY_SECONDS = 5
BOOTSTRAP_ERROR_MAX_RETRIES = 3
R18DEV_PLUGIN_ID = "sakuramedia_r18dev_metadata"
R18DEV_DATASET_SYNC_TASK_KEY = "sakuramedia_r18dev_metadata_sync_dataset"
R18DEV_DATASET_FILENAME = "r18dev.sqlite3"


def _schedule_bootstrap_job(
    scheduler: BaseScheduler,
    job_key: str,
    *,
    job_id: str,
    params: dict[str, Any] | None = None,
    should_enqueue: Callable[[], bool] | None = None,
) -> None:
    """把一次性引导任务挂成立刻入队的 date job；同 key 已有活跃任务时按 skip 忽略。"""
    job_def = JOB_REGISTRY_BY_KEY.get(job_key)
    if job_def is None:
        logger.warning("引导任务未在注册表中，跳过 job_key={}", job_key)
        return

    def _enqueue_bootstrap(attempt: int = 0) -> None:
        try:
            if should_enqueue is not None and not should_enqueue():
                return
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
            if attempt < BOOTSTRAP_ERROR_MAX_RETRIES:
                try:
                    scheduler.add_job(
                        _enqueue_bootstrap,
                        args=[attempt + 1],
                        trigger="date",
                        run_date=runtime_now() + timedelta(seconds=BOOTSTRAP_ERROR_RETRY_SECONDS),
                        id=f"{job_id}_retry",
                        replace_existing=True,
                        misfire_grace_time=None,
                    )
                except Exception:
                    logger.exception(
                        "Bootstrap job retry scheduling failed job_key={}",
                        job_def.task_key,
                    )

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
    """相似度 alias 缺失时安排首次构建；Qdrant 探测放在异步 date job 中，避免阻塞 API 启动。"""
    if not movie_similarity_enabled():
        return

    def _should_enqueue() -> bool:
        from src.service.discovery.qdrant_movie_similarity_store import (
            MovieSimilarityIndexError,
            get_qdrant_movie_similarity_store,
        )

        try:
            if get_qdrant_movie_similarity_store().is_ready():
                return False
        except MovieSimilarityIndexError as exc:
            logger.warning("检查影片相似度索引失败，仍安排启动构建 detail={}", exc)
        logger.info("影片相似度索引尚未就绪，安排一次启动构建")
        return True

    _schedule_bootstrap_job(
        scheduler,
        "movie_similarity_recompute",
        job_id="bootstrap_movie_similarity_index",
        should_enqueue=_should_enqueue,
    )


def _has_r18dev_dataset(db_path: Path) -> bool:
    try:
        return db_path.is_file() and db_path.stat().st_size > 0
    except OSError:
        return False


def _bootstrap_r18dev_dataset_sync(scheduler: BaseScheduler) -> None:
    """启用 R18.dev 插件且本地数据集缺失时，启动后自动安排一次同步。"""
    try:
        if R18DEV_DATASET_SYNC_TASK_KEY not in JOB_REGISTRY_BY_KEY:
            return
        db_path = (
            Path(settings.plugins.root_dir).expanduser()
            / R18DEV_PLUGIN_ID
            / "data"
            / R18DEV_DATASET_FILENAME
        )
        if _has_r18dev_dataset(db_path):
            return
        logger.info("首次部署检测：R18.dev 本地数据集缺失，安排一次启动同步 path={}", db_path)
        _schedule_bootstrap_job(
            scheduler,
            R18DEV_DATASET_SYNC_TASK_KEY,
            job_id="bootstrap_r18dev_dataset_sync",
            should_enqueue=lambda: not _has_r18dev_dataset(db_path),
        )
    except Exception:
        logger.exception("Skip bootstrap r18dev dataset sync due to unexpected error")


def _is_auto_schedule_active(job_def) -> bool:
    return (
        not job_def.manual_only
        and not job_disabled_reason(job_def.task_key)
        and not is_job_schedule_disabled(job_def.task_key)
    )


def _build_scheduler_with_crons(
    scheduler_cls: type[BaseScheduler] = BlockingScheduler,
) -> tuple[BaseScheduler, list[str]]:
    timezone = get_runtime_timezone()
    scheduler = scheduler_cls(
        executors={"default": ThreadPoolExecutor(4)},
        job_defaults={"coalesce": True, "max_instances": 1},
        timezone=timezone,
    )
    cron_parts: list[str] = []
    for job_def in JOB_REGISTRY:
        if not _is_auto_schedule_active(job_def):
            continue
        try:
            cron_expr = resolve_job_cron_expr(job_def)
            trigger = CronTrigger.from_crontab(cron_expr, timezone=timezone)
            cron_setting = get_job_cron_setting(job_def)
        except (ValueError, TypeError, RuntimeError) as exc:
            # 单个任务 cron 配置非法只跳过该任务并记录错误，不阻断单进程 API 启动。
            logger.error(
                "定时任务 cron 配置无效，已跳过调度 task_key={} detail={}",
                job_def.task_key,
                exc,
            )
            continue
        scheduler.add_job(
            enqueue_scheduled_job,
            args=[job_def],
            trigger=trigger,
            id=job_def.task_key,
            replace_existing=True,
        )
        cron_parts.append(f"{cron_setting}={cron_expr}")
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
    return scheduler, cron_parts


def build_scheduler(
    scheduler_cls: type[BaseScheduler] = BlockingScheduler,
) -> BaseScheduler:
    scheduler, _ = _build_scheduler_with_crons(scheduler_cls=scheduler_cls)
    return scheduler


def prepare_scheduler_runtime(
    scheduler_cls: type[BaseScheduler],
) -> tuple[BaseScheduler, TaskWorker]:
    # 先装配调度器（此时尚未 start），清理上次进程异常遗留的临时目录，再启动 worker 同步回收历史 running 行，
    # 既避免装配异常泄漏存活 worker 线程，也确保服务自重启同样清理残留临时目录而不误删运行期目录。
    from src.common.media_paths import cleanup_stale_temp_workspaces

    scheduler, cron_parts = _build_scheduler_with_crons(scheduler_cls=scheduler_cls)
    _bootstrap_gfriends_filetree_refresh(scheduler)
    _bootstrap_movie_similarity_index(scheduler)
    _bootstrap_r18dev_dataset_sync(scheduler)
    try:
        cleanup_stale_temp_workspaces()
    except Exception as exc:
        logger.warning("Cleanup stale temp workspaces on startup failed: {}", exc)
    worker = TaskWorker()
    worker.start()
    logger.info(
        "Starting scheduler runtime_timezone={} {}",
        get_runtime_timezone_name(),
        " ".join(cron_parts),
    )
    return scheduler, worker


def start_embedded_scheduler() -> tuple[BaseScheduler, TaskWorker] | None:
    global _ACTIVE_SCHEDULER
    if not settings.scheduler.enabled:
        return None
    scheduler, worker = prepare_scheduler_runtime(BackgroundScheduler)
    scheduler.start()
    with _ACTIVE_SCHEDULER_LOCK:
        _ACTIVE_SCHEDULER = scheduler
    return scheduler, worker


def stop_embedded_scheduler(runtime: tuple[BaseScheduler, TaskWorker] | None) -> None:
    global _ACTIVE_SCHEDULER
    if runtime is None:
        return
    scheduler, worker = runtime
    with _ACTIVE_SCHEDULER_LOCK:
        if _ACTIVE_SCHEDULER is scheduler:
            _ACTIVE_SCHEDULER = None
    worker.stop()
    scheduler.shutdown(wait=False)


def sync_job_schedule(task_key: str) -> None:
    """在单进程内嵌调度器上按最新配置热增删/重调度单个任务；独立 aps 进程需重启生效。"""
    with _ACTIVE_SCHEDULER_LOCK:
        scheduler = _ACTIVE_SCHEDULER
        if scheduler is None:
            return
        job_def = JOB_REGISTRY_BY_KEY.get(task_key)
        if job_def is None or not _is_auto_schedule_active(job_def):
            if scheduler.get_job(task_key) is not None:
                scheduler.remove_job(task_key)
            return
        cron_expr = resolve_job_cron_expr(job_def)
        trigger = CronTrigger.from_crontab(cron_expr, timezone=get_runtime_timezone())
        scheduler.add_job(
            enqueue_scheduled_job,
            args=[job_def],
            trigger=trigger,
            id=job_def.task_key,
            replace_existing=True,
        )


def get_job_next_run_at(task_key: str) -> datetime | None:
    with _ACTIVE_SCHEDULER_LOCK:
        scheduler = _ACTIVE_SCHEDULER
        if scheduler is None:
            return None
        job = scheduler.get_job(task_key)
        return job.next_run_time if job is not None else None


register_job_scheduler_hooks(
    sync_schedule=sync_job_schedule,
    get_next_run_at=get_job_next_run_at,
)
