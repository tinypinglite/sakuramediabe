from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import BaseScheduler
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from loguru import logger

from src.common.logging import configure_logging, file_log_enabled
from src.common.runtime_time import (
    get_runtime_timezone,
    get_runtime_timezone_name,
    runtime_now,
    utc_now_for_db,
)
from src.config.config import settings
from src.config.optional_services import (
    job_disabled_reason,
    movie_similarity_enabled,
)
from src.model import BackgroundTaskRun
from src.model.base import ensure_database_ready
from src.scheduler.registry import (
    JOB_REGISTRY,
    JOB_REGISTRY_BY_KEY,
    bootstrap_plugins,
)
from src.scheduler.worker import TaskWorker
from src.service.system import task_queue_service, telemetry_service
from src.service.system.activity.task_text import resolve_job_task_name
from src.service.system.job_service import (
    enqueue_scheduled_job,
    get_job_cron_setting,
    resolve_job_cron_expr,
    run_job,
    submit_manual_job,
)
from src.service.system.language_service import task_language_scope
from src.service.system.task_queue_service import (
    BOOTSTRAP_QUEUE_TASK_KEYS,
    DEFAULT_LEASE_SECONDS,
    FAILURE_CODE_QUEUE_LEASE_EXPIRED,
    INTERNAL_FAILURE_CODE_KEY,
    TaskQueueConflictError,
)

__all__ = [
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

BOOTSTRAP_RETRY_GRACE_SECONDS = 1
BOOTSTRAP_ERROR_RETRY_SECONDS = 5


class _BootstrapJobRunner:
    """把一次性启动引导任务的入队、租约守卫与短重试逻辑平铺成可追踪状态机。"""

    def __init__(
        self,
        scheduler: BaseScheduler,
        job_def,
        *,
        job_id: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        self.scheduler = scheduler
        self.job_def = job_def
        self.job_id = job_id
        self.retry_job_id = f"{job_id}_completion_guard"
        self.params = params

    def _remove_completion_guard(self) -> None:
        if self.scheduler.get_job(self.retry_job_id) is not None:
            self.scheduler.remove_job(self.retry_job_id)

    def _schedule_retry_at(self, delay_seconds: float, blocking_task_run_id: int | None) -> None:
        self._remove_completion_guard()
        self.scheduler.add_job(
            self.run,
            args=[blocking_task_run_id],
            trigger="date",
            run_date=runtime_now() + timedelta(seconds=delay_seconds),
            id=self.retry_job_id,
            replace_existing=True,
            misfire_grace_time=None,
        )

    def _schedule_completion_guard(self, task_run: BackgroundTaskRun) -> None:
        current_db_time = utc_now_for_db()
        if task_run.state == "running" and task_run.lease_expires_at is not None:
            target_db_time = task_run.lease_expires_at + timedelta(
                seconds=BOOTSTRAP_RETRY_GRACE_SECONDS
            )
        else:
            target_db_time = current_db_time + timedelta(
                seconds=DEFAULT_LEASE_SECONDS + BOOTSTRAP_RETRY_GRACE_SECONDS
            )
        delay_seconds = max(
            (target_db_time - current_db_time).total_seconds(),
            BOOTSTRAP_RETRY_GRACE_SECONDS,
        )
        self._schedule_retry_at(delay_seconds, task_run.id)

    def _enqueue(self) -> None:
        try:
            with task_language_scope():
                task_run = task_queue_service.enqueue(
                    task_key=self.job_def.task_key,
                    task_name=resolve_job_task_name(self.job_def),
                    trigger_type="startup",
                    params=self.params,
                    conflict="raise",
                )
        except TaskQueueConflictError as exc:
            if exc.blocking_task_run_id is None:
                self._schedule_retry_at(BOOTSTRAP_ERROR_RETRY_SECONDS, None)
                return
            self._follow_blocker(exc.blocking_task_run_id)
            return
        if task_run is not None:
            self._schedule_completion_guard(task_run)

    def _follow_blocker(self, blocking_task_run_id: int) -> None:
        blocker = task_queue_service.settle_bootstrap_blocker(
            task_key=self.job_def.task_key,
            task_run_id=blocking_task_run_id,
        )
        if blocker is None:
            self._enqueue()
            return
        if blocker.state == "completed":
            self._remove_completion_guard()
            return
        if blocker.state == "failed":
            failure_code = (blocker.result_summary or {}).get(INTERNAL_FAILURE_CODE_KEY)
            if (
                blocker.trigger_type == "startup"
                and failure_code != FAILURE_CODE_QUEUE_LEASE_EXPIRED
            ):
                # 业务失败保持原有单次执行语义；完成守卫只补偿进程/租约中断。
                self._remove_completion_guard()
                return
            self._enqueue()
            return
        if blocker.state in {"pending", "running"}:
            self._schedule_completion_guard(blocker)
            return
        self._enqueue()

    def run(self, blocking_task_run_id: int | None = None) -> None:
        try:
            ensure_database_ready()
            if blocking_task_run_id is None:
                self._enqueue()
            else:
                self._follow_blocker(blocking_task_run_id)
        except Exception:
            logger.exception("Bootstrap job enqueue failed job_key={}", self.job_def.task_key)
            try:
                self._schedule_retry_at(BOOTSTRAP_ERROR_RETRY_SECONDS, blocking_task_run_id)
            except Exception:
                logger.exception(
                    "Bootstrap job retry scheduling failed job_key={}", self.job_def.task_key
                )


def _schedule_bootstrap_job(
    scheduler: BaseScheduler,
    job_key: str,
    *,
    job_id: str,
    params: dict[str, Any] | None = None,
) -> None:
    """把一次性引导任务挂成立刻入队的 date job。"""
    if job_key not in BOOTSTRAP_QUEUE_TASK_KEYS:
        raise ValueError(f"unsupported_bootstrap_task_key: {job_key}")
    job_def = JOB_REGISTRY_BY_KEY.get(job_key)
    if job_def is None:
        logger.warning("引导任务未在注册表中，跳过 job_key={}", job_key)
        return
    runner = _BootstrapJobRunner(scheduler, job_def, job_id=job_id, params=params)
    scheduler.add_job(
        runner.run,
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


def _prepare_scheduler_runtime(
    scheduler_cls: type[BaseScheduler],
) -> tuple[BaseScheduler, TaskWorker]:
    scheduler = build_scheduler(scheduler_cls=scheduler_cls)
    _bootstrap_gfriends_filetree_refresh(scheduler)
    _bootstrap_movie_similarity_index(scheduler)
    worker = TaskWorker()
    worker.start()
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


def aps():
    if not settings.scheduler.enabled:
        logger.info("Scheduler is disabled by configuration")
        return
    if file_log_enabled():
        configure_logging(enable_file_log=True)
    database = ensure_database_ready()
    bootstrap_plugins()
    logger.info("Scheduler runtime database ready {}", type(database).__name__)
    scheduler, _worker = _prepare_scheduler_runtime(BlockingScheduler)
    scheduler.start()


def start_embedded_scheduler() -> tuple[BaseScheduler, TaskWorker] | None:
    if not settings.scheduler.enabled:
        return None
    scheduler, worker = _prepare_scheduler_runtime(BackgroundScheduler)
    scheduler.start()
    return scheduler, worker


def stop_embedded_scheduler(runtime: tuple[BaseScheduler, TaskWorker] | None) -> None:
    if runtime is None:
        return
    scheduler, worker = runtime
    worker.stop()
    scheduler.shutdown(wait=False)
