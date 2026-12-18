"""后台任务元信息查询、cron 解析、参数校验与入队服务。"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from datetime import datetime
from threading import Lock
from typing import Any

from apscheduler.triggers.cron import CronTrigger
from loguru import logger

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.config.config import settings
from src.config.config import update_job_schedule as persist_job_schedule_update
from src.config.optional_services import job_disabled_reason, require_job_enabled
from src.i18n import translate
from src.model import BackgroundTaskRun
from src.model.base import ensure_database_ready
from src.plugins.i18n import localize_json_schema
from src.scheduler.contracts import JobDefinition
from src.schema.system.jobs import (
    JobMetadataResource,
    JobScheduleUpdateRequest,
    ManualJobTriggerResponse,
)
from src.service.system import task_queue_service
from src.service.system.activity import TaskRunConflictError, task_runs
from src.service.system.activity.task_text import (
    has_failed_summary,
    resolve_job_task_name,
)
from src.service.system.language_service import (
    language_scope_if_needed,
    task_language_scope,
)
from src.service.system.task_queue_service import TaskQueueConflictError

_LIGHTWEIGHT_POLL_LOCKS_GUARD = Lock()
_LIGHTWEIGHT_POLL_LOCKS: dict[str, Lock] = {}
_JOB_SCHEDULE_SYNC_HOOK: Callable[[str], None] | None = None
_JOB_NEXT_RUN_RESOLVER: Callable[[str], datetime | None] | None = None


def register_job_scheduler_hooks(
    *,
    sync_schedule: Callable[[str], None],
    get_next_run_at: Callable[[str], datetime | None],
) -> None:
    """由调度运行时注入热重调度与下次触发时间查询，避免 service 反向依赖 scheduler.runtime。"""
    global _JOB_SCHEDULE_SYNC_HOOK, _JOB_NEXT_RUN_RESOLVER
    _JOB_SCHEDULE_SYNC_HOOK = sync_schedule
    _JOB_NEXT_RUN_RESOLVER = get_next_run_at


def get_lightweight_poll_lock(task_key: str) -> Lock:
    """返回轻量巡检与 worker 共享的按 task_key 进程内互斥锁，避免手动触发与定时巡检并发双跑。"""
    with _LIGHTWEIGHT_POLL_LOCKS_GUARD:
        lock = _LIGHTWEIGHT_POLL_LOCKS.get(task_key)
        if lock is None:
            lock = Lock()
            _LIGHTWEIGHT_POLL_LOCKS[task_key] = lock
        return lock


def _check_should_enqueue(job_def: JobDefinition) -> bool:
    """运行定时任务只读门控探针；探针异常时保守放行，让主任务暴露错误。"""
    if job_def.should_enqueue is None:
        return True
    try:
        return bool(job_def.should_enqueue())
    except Exception:
        logger.exception(
            "定时任务预检失败，保守放行执行 task_key={}",
            job_def.task_key,
        )
        return True


def _run_lightweight_poll_job(
    job_def: JobDefinition,
    *,
    clearing_unhealthy: bool = False,
) -> BackgroundTaskRun | None:
    """在进程内轻量执行高频巡检，仅在异常、告警、核销旧错或实质状态跃迁时写终态记录。"""
    poll_lock = get_lightweight_poll_lock(job_def.task_key)
    if not poll_lock.acquire(blocking=False):
        logger.debug(
            "轻量巡检仍在执行中，本次触发按 coalesce 跳过 task_key={}",
            job_def.task_key,
        )
        return None
    try:
        mutex_key = task_queue_service.build_mutex_key(job_def.task_key)
        if task_runs.find_task_run_by_mutex_key(mutex_key) is not None:
            logger.debug(
                "同名任务已在队列或手动执行中，本次轻量巡检跳过 task_key={}",
                job_def.task_key,
            )
            return None

        started_at = utc_now_for_db()
        started_mono = time.monotonic()
        with logger.contextualize(task=job_def.log_name), task_language_scope():
            task_name = resolve_job_task_name(job_def)
            try:
                result = job_def.handler(None, {})
            except Exception as exc:
                elapsed_ms = int((time.monotonic() - started_mono) * 1000)
                logger.exception(
                    "Scheduler lightweight task failed task_key={} elapsed_ms={}",
                    job_def.task_key,
                    elapsed_ms,
                )
                return task_runs.record_terminal_task_run(
                    task_key=job_def.task_key,
                    task_name=task_name,
                    trigger_type="scheduled",
                    state="failed",
                    started_at=started_at,
                    finished_at=utc_now_for_db(),
                    error_message=str(exc),
                    notify_result=job_def.notify_result,
                )

            summary = result if isinstance(result, dict) else {}
            has_warning = has_failed_summary(summary)
            should_record = (
                has_warning
                or clearing_unhealthy
                or (
                    bool(job_def.should_record_run(result))
                    if job_def.should_record_run is not None
                    else True
                )
                or task_runs.is_latest_terminal_run_unhealthy(job_def.task_key)
            )
            elapsed_ms = int((time.monotonic() - started_mono) * 1000)
            if not should_record:
                logger.debug(
                    "Scheduler lightweight task finished without changes "
                    "task_key={} elapsed_ms={} result={}",
                    job_def.task_key,
                    elapsed_ms,
                    result,
                )
                return None

            task_run = task_runs.record_terminal_task_run(
                task_key=job_def.task_key,
                task_name=task_name,
                trigger_type="scheduled",
                state="completed",
                started_at=started_at,
                finished_at=utc_now_for_db(),
                result_summary=summary,
                notify_result=job_def.notify_result,
            )
            logger.info(
                "Scheduler lightweight task finished task_key={} elapsed_ms={} result={}",
                job_def.task_key,
                elapsed_ms,
                result,
            )
            return task_run
    finally:
        poll_lock.release()


def is_job_schedule_disabled(task_key: str) -> bool:
    """用户是否关闭了该任务的自动调度（定时与流水线触发；不影响手动触发）。"""
    return task_key in settings.scheduler.disabled_jobs


def get_job_cron_setting(job_def: JobDefinition) -> str | None:
    """返回对外展示的 cron 配置路径。"""
    if job_def.manual_only:
        return None
    if job_def.plugin_id is not None:
        return f"plugins.job_crons.{job_def.plugin_id}.{job_def.task_key}"
    if job_def.cron_setting is None:
        raise RuntimeError(f"内建任务缺少 cron_setting task_key={job_def.task_key}")
    return job_def.cron_setting


def resolve_job_cron_expr(job_def: JobDefinition) -> str | None:
    """解析内建任务静态配置或插件任务显式覆盖后的 cron。"""
    if job_def.manual_only:
        return None
    if job_def.plugin_id is not None:
        cron_expr = (
            settings.plugins.job_crons
            .get(job_def.plugin_id, {})
            .get(job_def.task_key)
        )
        if cron_expr is not None:
            return cron_expr
        if job_def.default_cron is not None:
            return job_def.default_cron
        raise RuntimeError(f"插件任务缺少 cron task_key={job_def.task_key}")

    if job_def.cron_setting is None:
        return job_def.default_cron
    return getattr(settings.scheduler, job_def.cron_setting)


def validate_job_params(
    job_def: JobDefinition, payload: dict[str, Any] | None
) -> dict[str, Any] | None:
    """按 JobDefinition.params_schema 校验手动触发载荷，非法抛 ApiError(422)。"""
    if payload is None:
        if job_def.manual_only and job_def.params_schema is not None:
            raise ApiError(
                422,
                "invalid_job_params",
                f"任务 {job_def.task_key} 必须提供请求参数",
            )
        return None
    if job_def.params_schema is None:
        raise ApiError(
            422,
            "invalid_job_params",
            f"任务 {job_def.task_key} 不支持请求参数",
        )
    try:
        return job_def.params_schema.model_validate(payload).model_dump()
    except Exception as exc:
        raise ApiError(
            422,
            "invalid_job_params",
            f"任务 {job_def.task_key} 参数校验失败",
            {"detail": str(exc)},
        ) from exc


def enqueue_scheduled_job(job_def: JobDefinition) -> BackgroundTaskRun | None:
    """APS cron 触发入口：先过调度开关与只读门控，再按执行模式入队或轻量直跑。"""
    if is_job_schedule_disabled(job_def.task_key):
        logger.debug(
            "定时任务已被用户关闭自动调度，跳过本轮 task_key={}",
            job_def.task_key,
        )
        return None
    ensure_database_ready()
    clearing_unhealthy = False
    if not _check_should_enqueue(job_def):
        if not task_runs.is_latest_terminal_run_unhealthy(job_def.task_key):
            logger.debug(
                "定时任务无待办且最新终态健康，跳过本轮 task_key={}",
                job_def.task_key,
            )
            return None
        clearing_unhealthy = True

    if job_def.scheduled_mode == "lightweight_poll":
        return _run_lightweight_poll_job(
            job_def,
            clearing_unhealthy=clearing_unhealthy,
        )

    with task_language_scope():
        task_run = task_queue_service.enqueue(
            task_key=job_def.task_key,
            task_name=resolve_job_task_name(job_def),
            trigger_type="scheduled",
            scope_key=job_def.scope_key,
            conflict="skip",
        )
    if task_run is None:
        logger.info(
            "定时任务已在队列或执行中，本次触发按 coalesce 丢弃 task_key={}",
            job_def.task_key,
        )
    return task_run


def trigger_pipeline_job(job_def: JobDefinition | None) -> BackgroundTaskRun | None:
    """上游业务产出新待办后顺手触发下游任务；复用去重互斥，异常仅告警不拖垮上游。"""
    if (
        job_def is None
        or job_disabled_reason(job_def.task_key)
        or is_job_schedule_disabled(job_def.task_key)
    ):
        return None
    try:
        return enqueue_scheduled_job(job_def)
    except Exception:
        logger.warning(
            "流水线触发下游任务失败 task_key={}",
            job_def.task_key,
            exc_info=True,
        )
        return None


def submit_manual_job(
    job_def: JobDefinition,
    params: dict[str, Any] | None = None,
) -> BackgroundTaskRun:
    """手动触发入队（202 语义），由 worker 进程领取执行，冲突抛 TaskRunConflictError。"""
    require_job_enabled(job_def.task_key)
    ensure_database_ready()
    task_name = resolve_job_task_name(job_def)
    with language_scope_if_needed():
        for attempt in range(2):
            try:
                return task_queue_service.enqueue(
                    task_key=job_def.task_key,
                    task_name=task_name,
                    trigger_type="manual",
                    scope_key=job_def.scope_key,
                    params=params,
                    conflict="raise",
                )
            except TaskQueueConflictError as exc:
                if exc.blocking_task_run is not None:
                    raise TaskRunConflictError(exc.blocking_task_run) from exc
                # 阻塞方在撞唯一索引到反查 mutex 之间恰好结束释放锁时，仅重试一次入队。
                if attempt == 1:
                    raise
        raise AssertionError("unreachable manual job enqueue retry state")


def run_job(
    job_def: JobDefinition,
    *,
    trigger_type: str = "scheduled",
    params: dict[str, Any] | None = None,
) -> BackgroundTaskRun | None:
    """统一任务入口：只入队，实际执行始终由 worker 完成。"""
    if trigger_type == "scheduled":
        return enqueue_scheduled_job(job_def)
    return submit_manual_job(job_def, params=params)


def list_jobs(jobs: Sequence[JobDefinition]) -> list[JobMetadataResource]:
    latest = task_runs.latest_task_runs_by_keys([job.task_key for job in jobs])
    resources: list[JobMetadataResource] = []
    for job_def in jobs:
        disabled_reason = job_disabled_reason(job_def.task_key)
        is_schedulable = not job_def.manual_only
        schedule_enabled = is_schedulable and not is_job_schedule_disabled(job_def.task_key)
        last_run = latest.get(job_def.task_key)
        resources.append(
            JobMetadataResource(
                task_key=job_def.task_key,
                log_name=job_def.log_name,
                cli_name=job_def.cli_name,
                cli_help=resolve_job_task_name(job_def),
                plugin_id=job_def.plugin_id,
                cron_setting=get_job_cron_setting(job_def),
                cron_expr=resolve_job_cron_expr(job_def),
                disabled_reason=disabled_reason,
                is_schedulable=is_schedulable,
                schedule_enabled=schedule_enabled,
                next_run_at=(
                    _JOB_NEXT_RUN_RESOLVER(job_def.task_key)
                    if (
                        _JOB_NEXT_RUN_RESOLVER is not None
                        and is_schedulable
                        and schedule_enabled
                        and not disabled_reason
                    )
                    else None
                ),
                manual_trigger_allowed=job_def.manual_trigger_allowed and not disabled_reason,
                params_schema=(
                    localize_json_schema(job_def.params_schema.model_json_schema())
                    if job_def.params_schema is not None
                    else None
                ),
                last_task_run=(
                    task_runs.to_task_run_resource(last_run) if last_run else None
                ),
            )
        )
    return resources


def update_job_schedule(
    job_def: JobDefinition | None,
    *,
    task_key: str,
    payload: JobScheduleUpdateRequest,
) -> JobMetadataResource:
    """更新单个任务的执行周期或自动调度开关，并同步内嵌调度器立即生效。"""
    if job_def is None:
        raise ApiError(
            404,
            "job_not_found",
            translate("system.jobs.not_found", task_key=task_key, default=f"未知任务 task_key={task_key}"),
        )
    if job_def.manual_only:
        raise ApiError(
            422,
            "job_not_schedulable",
            translate("system.jobs.not_schedulable", default="该任务仅支持手动执行，无法配置调度周期"),
        )
    require_job_enabled(job_def.task_key)
    normalized_cron: str | None = None
    if payload.cron_expr is not None:
        normalized_cron = payload.cron_expr.strip()
        try:
            CronTrigger.from_crontab(normalized_cron)
        except (TypeError, ValueError) as exc:
            raise ApiError(
                422,
                "invalid_cron_expr",
                translate(
                    "system.jobs.invalid_cron",
                    cron_expr=normalized_cron,
                    default=f"Cron 表达式无效：{normalized_cron}",
                ),
            ) from exc

    persist_job_schedule_update(
        task_key=job_def.task_key,
        cron_setting=job_def.cron_setting,
        plugin_id=job_def.plugin_id,
        cron_expr=normalized_cron,
        schedule_enabled=payload.schedule_enabled,
    )
    if _JOB_SCHEDULE_SYNC_HOOK is not None:
        _JOB_SCHEDULE_SYNC_HOOK(job_def.task_key)
    return list_jobs([job_def])[0]


def trigger_job(
    job_def: JobDefinition | None,
    *,
    task_key: str,
    payload: dict[str, Any] | None = None,
) -> ManualJobTriggerResponse:
    if job_def is None:
        raise ApiError(404, "job_not_found", f"未知任务 task_key={task_key}")
    if not job_def.manual_trigger_allowed:
        raise ApiError(
            403,
            "manual_trigger_forbidden",
            f"任务 {task_key} 不允许通过接口手动触发",
        )
    params = validate_job_params(job_def, payload)
    try:
        task_run = submit_manual_job(job_def, params=params)
    except TaskRunConflictError as exc:
        blocking = exc.blocking_task_run
        raise ApiError(
            409,
            "task_conflict",
            str(exc),
            details={
                "blocking_task_run_id": blocking.id,
                "blocking_trigger_type": blocking.trigger_type,
                "blocking_state": blocking.state,
            },
        ) from exc
    except TaskQueueConflictError as exc:
        raise ApiError(409, "task_conflict", str(exc)) from exc
    return ManualJobTriggerResponse(
        task_run_id=task_run.id,
        task_key=task_key,
        state=task_run.state,
    )
