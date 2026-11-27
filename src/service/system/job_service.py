"""后台任务元信息查询、cron 解析、参数校验与入队服务。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from loguru import logger

from src.common.errors import ApiError
from src.config.config import settings
from src.config.optional_services import job_disabled_reason, require_job_enabled
from src.model import BackgroundTaskRun
from src.model.base import ensure_database_ready
from src.plugins.i18n import localize_json_schema
from src.scheduler.contracts import JobDefinition
from src.schema.system.jobs import JobMetadataResource, ManualJobTriggerResponse
from src.service.system import task_queue_service
from src.service.system.activity import TaskRunConflictError, task_runs
from src.service.system.activity.task_text import resolve_job_task_name
from src.service.system.language_service import (
    language_scope_if_needed,
    task_language_scope,
)
from src.service.system.task_queue_service import TaskQueueConflictError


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
        if job_def.default_cron is not None:
            return job_def.default_cron
        raise RuntimeError(f"内建任务缺少 cron task_key={job_def.task_key}")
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
    """APS cron 触发只入队不执行，由 worker 领取；同 task_key 冲突按 coalesce 跳过。"""
    ensure_database_ready()
    with task_language_scope():
        task_run = task_queue_service.enqueue(
            task_key=job_def.task_key,
            task_name=resolve_job_task_name(job_def),
            trigger_type="scheduled",
            conflict="skip",
        )
    if task_run is None:
        logger.info(
            "定时任务已在队列或执行中，本次触发按 coalesce 丢弃 task_key={}",
            job_def.task_key,
        )
    return task_run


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
                    params=params,
                    conflict="raise",
                )
            except TaskQueueConflictError as exc:
                blocking_task_run = (
                    BackgroundTaskRun.get_or_none(
                        BackgroundTaskRun.id == exc.blocking_task_run_id
                    )
                    if exc.blocking_task_run_id is not None
                    else None
                )
                if blocking_task_run is not None:
                    raise TaskRunConflictError(blocking_task_run) from exc
                # 阻塞方在撞唯一索引到反查之间恰好结束释放锁时，仅重试一次入队。
                if attempt == 1:
                    raise


def run_job(
    job_def: JobDefinition,
    *,
    trigger_type: str = "scheduled",
    params: dict[str, Any] | None = None,
) -> BackgroundTaskRun | None:
    """统一任务入口：只入队，实际执行始终由 worker 完成。"""
    ensure_database_ready()
    if trigger_type == "scheduled":
        return enqueue_scheduled_job(job_def)
    return submit_manual_job(job_def, params=params)


def _build_metadata(
    job_def: JobDefinition,
    last_run: BackgroundTaskRun | None,
) -> JobMetadataResource:
    disabled_reason = job_disabled_reason(job_def.task_key)
    return JobMetadataResource(
        task_key=job_def.task_key,
        log_name=job_def.log_name,
        cli_name=job_def.cli_name,
        cli_help=resolve_job_task_name(job_def),
        plugin_id=job_def.plugin_id,
        cron_setting=get_job_cron_setting(job_def),
        cron_expr=resolve_job_cron_expr(job_def),
        disabled_reason=disabled_reason,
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


def list_jobs(jobs: Sequence[JobDefinition]) -> list[JobMetadataResource]:
    latest = task_runs.latest_task_runs_by_keys([job.task_key for job in jobs])
    return [_build_metadata(job_def, latest.get(job_def.task_key)) for job_def in jobs]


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
