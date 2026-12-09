"""任务名、任务结果摘要与活动查询过滤辅助函数。

任务名在创建 BackgroundTaskRun 时落库，之后不再重译；插件任务用
``cli_help_i18n``，宿主任务用语言包 ``tasks.<task_key>.name``。
"""

from __future__ import annotations

from src.common.errors import ApiError
from src.i18n import translate
from src.i18n.locale import DEFAULT_LANGUAGE
from src.plugins.i18n import resolve_text
from src.scheduler.contracts import JobDefinition


def resolve_task_name(task_key: str, task_name: str | None = None) -> str:
    """解析宿主任务名；动态传入的名称（不等于默认中文任务名）保持原样。"""
    default_zh_name = translate(
        f"tasks.{task_key}.name", locale=DEFAULT_LANGUAGE, default=""
    )
    provided = (task_name or "").strip()
    if provided and provided != default_zh_name:
        return provided
    translated = translate(f"tasks.{task_key}.name", default="")
    return translated or provided or default_zh_name or task_key


def resolve_job_cli_help(job_def: JobDefinition) -> str:
    return resolve_text(job_def.cli_help, job_def.cli_help_i18n)


def resolve_job_task_name(job_def: JobDefinition) -> str:
    if job_def.plugin_id is not None:
        return resolve_job_cli_help(job_def)
    translated = translate(f"tasks.{job_def.task_key}.name", default="")
    return translated or job_def.cli_help


def has_failed_summary(summary: dict | None) -> bool:
    """summary 是否存在需要告警的失败计数或配额提前暂停状态。

    通知 warning 与 TaskRunResource.has_warning 必须保持同一判定。
    """
    if not summary:
        return False
    if bool(summary.get("quota_exhausted")):
        return True
    return any(
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value > 0
        and "failed" in key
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
