"""活动中心任务运行与通知的保留期清理。"""

from __future__ import annotations

from datetime import timedelta

from loguru import logger

from src.common.runtime_time import utc_now_for_db
from src.config.config import settings
from src.model import BackgroundTaskRun, SystemNotification
from src.model.base import get_database
from src.service.system.activity import task_runs
from src.service.system.activity.task_runs import TERMINAL_TASK_RUN_STATES


def _cleanup_task_runs(retention_per_key: int) -> int:
    deleted_total = 0
    task_keys = [
        row.task_key
        for row in BackgroundTaskRun.select(BackgroundTaskRun.task_key).distinct()
    ]
    for task_key in task_keys:
        # 保留额只在终态历史内计算；pending/running 无论 id 多旧都不能被清理。
        threshold_id = (
            BackgroundTaskRun.select(BackgroundTaskRun.id)
            .where(
                BackgroundTaskRun.task_key == task_key,
                BackgroundTaskRun.state.in_(TERMINAL_TASK_RUN_STATES),
            )
            .order_by(BackgroundTaskRun.id.desc())
            .limit(1)
            .offset(retention_per_key)
            .scalar()
        )
        if threshold_id is None:
            continue
        stale_condition = (
            (BackgroundTaskRun.task_key == task_key)
            & (BackgroundTaskRun.state.in_(TERMINAL_TASK_RUN_STATES))
            & (BackgroundTaskRun.id <= threshold_id)
        )
        with get_database().atomic():
            stale_ids = BackgroundTaskRun.select(BackgroundTaskRun.id).where(
                stale_condition
            )
            deleted_total += task_runs.delete_task_runs_by_ids(stale_ids)
    return deleted_total


def _cleanup_notifications(retention_days: int) -> int:
    # 只清理已读且读取时间超过保留窗口的通知；未读通知（read_at 为空）一律保留。
    cutoff = utc_now_for_db() - timedelta(days=retention_days)
    with get_database().atomic():
        return (
            SystemNotification.delete()
            .where(
                (SystemNotification.is_read == True)
                & (SystemNotification.read_at < cutoff)
            )
            .execute()
        )


def cleanup() -> dict[str, int]:
    """清理超保留期的终态任务记录、已读通知及临时元数据检索/手动刮削预览缓存。"""
    from src.service.catalog import movie_manual_scrape_service
    from src.service.transfers.imports import metadata_search_service

    scheduler_settings = settings.scheduler
    logger.info(
        "Activity record cleanup started task_run_retention_per_key={} notification_retention_days={}",
        scheduler_settings.activity_task_run_retention_per_key,
        scheduler_settings.activity_notification_read_retention_days,
    )
    deleted_task_runs = _cleanup_task_runs(
        scheduler_settings.activity_task_run_retention_per_key
    )
    deleted_notifications = _cleanup_notifications(
        scheduler_settings.activity_notification_read_retention_days
    )
    deleted_metadata_search_assets = metadata_search_service.cleanup_search_assets()
    deleted_manual_scrape_previews = (
        movie_manual_scrape_service.cleanup_expired_previews()
    )
    stats = {
        "deleted_task_runs": deleted_task_runs,
        "deleted_notifications": deleted_notifications,
        "deleted_metadata_search_assets": deleted_metadata_search_assets,
        "deleted_manual_scrape_previews": deleted_manual_scrape_previews,
    }
    logger.info("Activity record cleanup finished: {}", stats)
    return stats
