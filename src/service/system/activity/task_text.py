"""任务名、任务结果摘要与活动查询过滤辅助函数。

任务名在创建 BackgroundTaskRun 时落库，之后不再重译；插件任务用
``cli_help_i18n``，宿主任务用 ``tasks.<task_key>.name``，缺失时保留原有中文。
"""

from __future__ import annotations

from src.api.exception.errors import ApiError
from src.i18n import translate
from src.plugins.i18n import resolve_text
from src.scheduler.contracts import JobDefinition

TASK_NAME_REGISTRY = {
    "actor_subscription_sync": "订阅演员影片同步",
    "subscribed_movie_auto_download": "已订阅缺失影片自动下载",
    "movie_stats_sync": "影片互动数与热度同步",
    "movie_similarity_recompute": "影片相似度重算",
    "download_task_sync": "下载任务状态同步",
    "download_task_auto_import": "已完成下载自动导入",
    "media_file_hash_backfill": "媒体文件哈希补算",
    "media_video_info_backfill": "媒体信息回填",
    "media_file_scan": "媒体文件巡检",
    "media_thumbnail_generation": "媒体缩略图生成",
    "image_search_index": "图像搜索索引构建",
    "moment_recommendation_generate": "推荐时刻生成",
    "daily_recommendation_generate": "每日推荐快照生成",
    "gfriends_filetree_refresh": "GFriends 缓存刷新",
    "activity_record_cleanup": "任务记录清理",
    "library_import": "媒体库导入",
    "media_storage_transfer": "媒体存储迁移",
    "batch_operation": "批量操作",
}


def resolve_task_name(task_key: str, task_name: str | None = None) -> str:
    """解析宿主任务名；动态传入的名称（不等于注册表名）保持原样。"""
    registry_name = TASK_NAME_REGISTRY.get(task_key)
    provided = (task_name or "").strip()
    if provided and provided != registry_name:
        return provided
    translated = translate(f"tasks.{task_key}.name", default="")
    return translated or provided or registry_name or task_key


def resolve_job_cli_help(job_def: JobDefinition) -> str:
    return resolve_text(job_def.cli_help, job_def.cli_help_i18n)


def resolve_job_task_name(job_def: JobDefinition) -> str:
    if job_def.plugin_id is not None:
        return resolve_job_cli_help(job_def)
    translated = translate(f"tasks.{job_def.task_key}.name", default="")
    return translated or TASK_NAME_REGISTRY.get(job_def.task_key) or job_def.cli_help


def has_failed_summary(summary: dict | None) -> bool:
    """summary 是否存在大于 0 的 failed 计数（键名含 failed 的数值项）。

    通知 warning 与 TaskRunResource.has_warning 必须保持同一判定。
    """
    if not summary:
        return False
    return any(
        isinstance(value, (int, float)) and value > 0 and "failed" in key
        for key, value in summary.items()
    )


def normalize_string_filter(value: str | None) -> str | None:
    normalized = (value or "").strip()
    return normalized or None


def normalize_allowed_filter(
    value: str | None,
    *,
    field_name: str,
    allowed_values: set[str],
) -> str | None:
    normalized = normalize_string_filter(value)
    if normalized is None:
        return None
    normalized = normalized.lower()
    if normalized not in allowed_values:
        raise ApiError(
            422,
            "invalid_activity_filter",
            f"{field_name} is invalid",
            {"field_name": field_name, "value": value, "allowed_values": sorted(allowed_values)},
        )
    return normalized
