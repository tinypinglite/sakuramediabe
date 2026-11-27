from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from typing import Any

import peewee

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.model import BackgroundTaskRun, SystemNotification
from src.model.base import get_database
from src.schema.common.pagination import PageResponse
from src.schema.system.activity import (
    ActivityBootstrapResource,
    TaskRunAttentionResource,
    TaskRunResource,
)
from src.service.helpers import paginate, require_by_id
from src.service.system.activity.notifications import NotificationService
from src.service.system.activity.task_text import (
    has_failed_summary,
    normalize_allowed_filter,
    normalize_string_filter,
    resolve_task_name,
)

ALLOWED_TASK_TRIGGER_TYPES = {"scheduled", "manual", "startup", "internal", "plugin"}
ALLOWED_TASK_STATES = {"pending", "running", "completed", "failed"}
ALLOWED_TASK_RUN_SCOPES = {"all", "operations"}
ACTIVE_TASK_RUN_STATES = {"pending", "running"}
TERMINAL_TASK_RUN_STATES = ("completed", "failed")
ATTENTION_FAILURE_WINDOW_DAYS = 7
ACTIVITY_BOOTSTRAP_PAGE_SIZE = 20
LATEST_SUCCESS_ONLY_TASK_KEYS = frozenset(
    {
        "download_task_sync",
        "download_task_auto_import",
        "media_thumbnail_generation",
        "image_search_index",
    }
)
TASK_RUN_SORT_FIELDS = {
    "started_at:desc": (BackgroundTaskRun.started_at.desc(), BackgroundTaskRun.id.desc()),
    "started_at:asc": (BackgroundTaskRun.started_at.asc(), BackgroundTaskRun.id.asc()),
    "created_at:desc": (BackgroundTaskRun.created_at.desc(), BackgroundTaskRun.id.desc()),
    "created_at:asc": (BackgroundTaskRun.created_at.asc(), BackgroundTaskRun.id.asc()),
    "updated_at:desc": (BackgroundTaskRun.updated_at.desc(), BackgroundTaskRun.id.desc()),
    "updated_at:asc": (BackgroundTaskRun.updated_at.asc(), BackgroundTaskRun.id.asc()),
}


def merge_summary(
    base_summary: dict[str, Any], summary_patch: dict[str, Any] | None
) -> dict[str, Any]:
    if not summary_patch:
        return dict(base_summary)
    merged = dict(base_summary)
    merged.update(summary_patch)
    return merged


def _format_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def format_result_text(summary: dict[str, Any] | None) -> str | None:
    if not summary:
        return None
    fragments = [
        f"{key}={_format_scalar(value)}"
        for key, value in summary.items()
        if not isinstance(value, (dict, list)) and value is not None
    ]
    return " ".join(fragments) if fragments else None


def get_activity_bootstrap(
    *,
    notification_category: str | None = None,
    task_state: str | None = None,
    task_key: str | None = None,
    task_trigger_type: str | None = None,
    task_sort: str | None = None,
    task_scope: str | None = None,
) -> ActivityBootstrapResource:
    """活动中心首屏快照：固定在同一 repeatable-read 事务内读取。"""
    with get_database().atomic(isolation_level="repeatable read"):
        notifications = NotificationService.page_notifications(
            NotificationService.build_notification_query(category=notification_category),
            page=1,
            page_size=ACTIVITY_BOOTSTRAP_PAGE_SIZE,
        )
        task_runs = TaskRunService.page_task_runs(
            TaskRunService.build_task_run_query(
                state=task_state,
                task_key=task_key,
                trigger_type=task_trigger_type,
                sort=task_sort,
                scope=task_scope,
            ),
            page=1,
            page_size=ACTIVITY_BOOTSTRAP_PAGE_SIZE,
        )
        return ActivityBootstrapResource(
            notifications=notifications,
            unread_count=NotificationService.get_unread_count(),
            active_task_runs=TaskRunService.list_active_task_runs(),
            task_runs=task_runs,
        )


class TaskRunService:
    @staticmethod
    def _lock_task_run(task_run_id: int) -> BackgroundTaskRun:
        """锁定并重读 task_run，供状态转移在同一事务内裁决唯一赢家。"""
        return (
            BackgroundTaskRun.select()
            .where(BackgroundTaskRun.id == task_run_id)
            .for_update()
            .get()
        )

    @staticmethod
    def to_task_run_resource(task_run: BackgroundTaskRun) -> TaskRunResource:
        resource = TaskRunResource.model_validate(task_run)
        resource.has_warning = has_failed_summary(task_run.result_summary)
        if (
            task_run.task_key == "media_storage_transfer"
            and isinstance(resource.result_summary, dict)
            and isinstance(resource.result_summary.get("files"), list)
        ):
            # 逐文件明细由 /media-transfers/{id}/files 按需读取；任务列表每 3 秒轮询，
            # 这里只保留计数标记，避免一次迁移的完整文件清单反复传输。
            summary = dict(resource.result_summary)
            files = summary.pop("files")
            summary["file_details"] = {"count": len(files)}
            resource.result_summary = summary
        return resource

    @staticmethod
    def delete_task_runs_by_ids(task_run_ids: Iterable[int]) -> int:
        """删除任务运行并解除通知引用；调用方负责事务边界。"""
        ids = list(task_run_ids)
        if not ids:
            return 0
        SystemNotification.update(related_task_run=None).where(
            SystemNotification.related_task_run.in_(ids)
        ).execute()
        return BackgroundTaskRun.delete().where(BackgroundTaskRun.id.in_(ids)).execute()

    @classmethod
    def _compact_success_history(cls, task_run: BackgroundTaskRun) -> None:
        """高频任务只保留最近一次无告警的成功记录。"""
        if (
            task_run.task_key not in LATEST_SUCCESS_ONLY_TASK_KEYS
            or task_run.state != "completed"
            or has_failed_summary(task_run.result_summary)
        ):
            return
        previous_clean_success_ids = [
            run.id
            for run in BackgroundTaskRun.select(
                BackgroundTaskRun.id, BackgroundTaskRun.result_summary
            ).where(
                BackgroundTaskRun.task_key == task_run.task_key,
                BackgroundTaskRun.state == "completed",
                BackgroundTaskRun.id < task_run.id,
            )
            if not has_failed_summary(run.result_summary)
        ]
        cls.delete_task_runs_by_ids(previous_clean_success_ids)

    @classmethod
    def build_task_run_query(
        cls,
        *,
        state: str | None = None,
        task_key: str | None = None,
        trigger_type: str | None = None,
        sort: str | None = None,
        scope: str | None = None,
    ):
        normalized_state = normalize_allowed_filter(
            state, field_name="state", allowed_values=ALLOWED_TASK_STATES
        )
        normalized_trigger_type = normalize_allowed_filter(
            trigger_type,
            field_name="trigger_type",
            allowed_values=ALLOWED_TASK_TRIGGER_TYPES,
        )
        normalized_task_key = normalize_string_filter(task_key)
        normalized_scope = normalize_allowed_filter(
            scope, field_name="scope", allowed_values=ALLOWED_TASK_RUN_SCOPES
        )
        order_by = TASK_RUN_SORT_FIELDS.get((sort or "started_at:desc").strip().lower())
        if order_by is None:
            raise ApiError(
                422,
                "invalid_task_run_sort",
                "任务排序规则不合法",
                {"sort": sort, "allowed_values": sorted(TASK_RUN_SORT_FIELDS)},
            )

        query = BackgroundTaskRun.select()
        if normalized_state is not None:
            query = query.where(BackgroundTaskRun.state == normalized_state)
        if normalized_trigger_type is not None:
            query = query.where(BackgroundTaskRun.trigger_type == normalized_trigger_type)
        if normalized_task_key is not None:
            query = query.where(BackgroundTaskRun.task_key == normalized_task_key)
        if normalized_scope == "operations":
            # 操作视图剔除「定时任务正常跑完」的噪声；失败/告警和手动触发一律保留。
            query = query.where(
                (BackgroundTaskRun.trigger_type != "scheduled")
                | (BackgroundTaskRun.state != "completed")
            )
        return query.order_by(*order_by)

    @classmethod
    def page_task_runs(cls, query, *, page: int, page_size: int) -> PageResponse[TaskRunResource]:
        return paginate(
            query,
            page,
            page_size,
            error_code="invalid_pagination",
            item_mapper=cls.to_task_run_resource,
            response_model=PageResponse[TaskRunResource],
        )

    @staticmethod
    def create_task_run(
        *,
        task_key: str,
        task_name: str | None = None,
        trigger_type: str,
        state: str = "pending",
        mutex_key: str | None = None,
        scope_key: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> BackgroundTaskRun:
        normalized_trigger_type = normalize_allowed_filter(
            trigger_type,
            field_name="trigger_type",
            allowed_values=ALLOWED_TASK_TRIGGER_TYPES,
        )
        normalized_state = normalize_allowed_filter(
            state, field_name="state", allowed_values=ALLOWED_TASK_STATES
        )
        current = utc_now_for_db()
        with get_database().atomic():
            return BackgroundTaskRun.create(
                task_key=task_key,
                task_name=resolve_task_name(task_key, task_name),
                trigger_type=normalized_trigger_type or "internal",
                mutex_key=normalize_string_filter(mutex_key),
                scope_key=normalize_string_filter(scope_key),
                state=normalized_state or "pending",
                started_at=current if normalized_state == "running" else None,
                result_summary={},
                params=params,
                scheduled_at=current,
            )

    @classmethod
    def mark_task_run_running(cls, task_run_id: int) -> BackgroundTaskRun:
        """仅执行 pending -> running；其它状态原样返回且不产生任何写入。"""
        with get_database().atomic():
            task_run = cls._lock_task_run(task_run_id)
            if task_run.state != "pending":
                return task_run
            current = utc_now_for_db()
            task_run.state = "running"
            if task_run.started_at is None:
                task_run.started_at = current
            task_run.updated_at = current
            task_run.save()
            return task_run

    @classmethod
    def update_task_run_progress(
        cls,
        task_run_id: int,
        *,
        current: int | None = None,
        total: int | None = None,
        text: str | None = None,
        summary_patch: dict[str, Any] | None = None,
    ) -> BackgroundTaskRun:
        """仅更新 active run 的显式进度字段；终态行原样返回且零写入。"""
        with get_database().atomic():
            task_run = cls._lock_task_run(task_run_id)
            if task_run.state not in ACTIVE_TASK_RUN_STATES:
                return task_run
            updates: dict[Any, Any] = {BackgroundTaskRun.updated_at: utc_now_for_db()}
            if current is not None:
                updates[BackgroundTaskRun.progress_current] = int(current)
            if total is not None:
                updates[BackgroundTaskRun.progress_total] = int(total)
            if text is not None:
                updates[BackgroundTaskRun.progress_text] = text
            if summary_patch:
                updates[BackgroundTaskRun.result_summary] = merge_summary(
                    task_run.result_summary or {}, summary_patch
                )
            BackgroundTaskRun.update(updates).where(
                BackgroundTaskRun.id == task_run_id,
                BackgroundTaskRun.state.in_(ACTIVE_TASK_RUN_STATES),
            ).execute()
            return BackgroundTaskRun.get_by_id(task_run_id)

    @classmethod
    def complete_task_run(
        cls,
        task_run_id: int,
        *,
        result_summary: dict[str, Any] | None = None,
        result_text: str | None = None,
        notify_result: bool = True,
    ) -> BackgroundTaskRun:
        """把 active run 原子收口为 completed；已终态时只返回当前持久行。"""
        task_run, _ = cls._complete_task_run_transition(
            task_run_id,
            result_summary=result_summary,
            result_text=result_text,
            notify_result=notify_result,
        )
        return task_run

    @classmethod
    def _complete_task_run_transition(
        cls,
        task_run_id: int,
        *,
        result_summary: dict[str, Any] | None = None,
        result_text: str | None = None,
        notify_result: bool = True,
    ) -> tuple[BackgroundTaskRun, bool]:
        """完成终态 CAS 的内部结果；bool 供执行器判断自己是否赢得转移。"""
        with get_database().atomic():
            task_run = cls._lock_task_run(task_run_id)
            if task_run.state not in ACTIVE_TASK_RUN_STATES:
                return task_run, False
            current = utc_now_for_db()
            task_run.state = "completed"
            task_run.finished_at = current
            task_run.mutex_key = None
            task_run.lease_expires_at = None
            task_run.result_summary = merge_summary(task_run.result_summary or {}, result_summary)
            task_run.result_text = result_text or format_result_text(task_run.result_summary)
            task_run.updated_at = current
            task_run.save()
            if notify_result:
                NotificationService.notify_task_result(task_run, failed=False)
            cls._compact_success_history(task_run)
            return task_run, True

    @classmethod
    def fail_task_run(
        cls,
        task_run_id: int,
        *,
        error_message: str,
        result_summary: dict[str, Any] | None = None,
        notify_result: bool = True,
    ) -> BackgroundTaskRun:
        """把 active run 原子收口为 failed；已终态时只返回当前持久行。"""
        task_run, _ = cls._fail_task_run_transition(
            task_run_id,
            error_message=error_message,
            result_summary=result_summary,
            notify_result=notify_result,
        )
        return task_run

    @classmethod
    def _fail_task_run_transition(
        cls,
        task_run_id: int,
        *,
        error_message: str,
        result_summary: dict[str, Any] | None = None,
        notify_result: bool = True,
    ) -> tuple[BackgroundTaskRun, bool]:
        with get_database().atomic():
            task_run = cls._lock_task_run(task_run_id)
            transitioned = cls.fail_locked_task_run(
                task_run,
                error_message=error_message,
                result_summary=result_summary,
                notify_result=notify_result,
            )
            return task_run, transitioned

    @staticmethod
    def fail_locked_task_run(
        task_run: BackgroundTaskRun,
        *,
        error_message: str,
        result_summary: dict[str, Any] | None = None,
        notify_result: bool = True,
    ) -> bool:
        """在调用方已持有行锁时尝试失败收口，返回是否真正完成状态转移。"""
        if task_run.state not in ACTIVE_TASK_RUN_STATES:
            return False
        current = utc_now_for_db()
        task_run.state = "failed"
        task_run.finished_at = current
        task_run.mutex_key = None
        task_run.lease_expires_at = None
        task_run.error_message = error_message
        task_run.result_summary = merge_summary(
            task_run.result_summary or {}, result_summary
        )
        task_run.updated_at = current
        task_run.save()
        if notify_result:
            NotificationService.notify_task_result(task_run, failed=True)
        return True

    @staticmethod
    def find_task_run_by_mutex_key(mutex_key: str) -> BackgroundTaskRun | None:
        normalized_mutex_key = normalize_string_filter(mutex_key)
        if normalized_mutex_key is None:
            return None
        return (
            BackgroundTaskRun.select()
            .where(BackgroundTaskRun.mutex_key == normalized_mutex_key)
            .order_by(BackgroundTaskRun.id.asc())
            .first()
        )

    @classmethod
    def list_task_runs(
        cls,
        *,
        page: int = 1,
        page_size: int = 20,
        state: str | None = None,
        task_key: str | None = None,
        trigger_type: str | None = None,
        sort: str | None = None,
        scope: str | None = None,
    ) -> PageResponse[TaskRunResource]:
        return cls.page_task_runs(
            cls.build_task_run_query(
                state=state,
                task_key=task_key,
                trigger_type=trigger_type,
                sort=sort,
                scope=scope,
            ),
            page=page,
            page_size=page_size,
        )

    @classmethod
    def list_attention_task_runs(cls, *, limit: int = 50) -> list[TaskRunAttentionResource]:
        """按任务聚合的待关注项：最新终态失败，或最新完成但带 failed 计数告警。"""
        latest_terminal_ids = (
            BackgroundTaskRun.select(peewee.fn.MAX(BackgroundTaskRun.id))
            .where(BackgroundTaskRun.state.in_(TERMINAL_TASK_RUN_STATES))
            .group_by(BackgroundTaskRun.task_key)
        )
        issue_runs = [
            run
            for run in BackgroundTaskRun.select().where(
                BackgroundTaskRun.id.in_(latest_terminal_ids)
            )
            if run.state == "failed"
            or (run.state == "completed" and has_failed_summary(run.result_summary))
        ]
        if not issue_runs:
            return []

        since = utc_now_for_db() - timedelta(days=ATTENTION_FAILURE_WINDOW_DAYS)
        failed_counts = {
            row.task_key: row.failed_count
            for row in (
                BackgroundTaskRun.select(
                    BackgroundTaskRun.task_key,
                    peewee.fn.COUNT(BackgroundTaskRun.id).alias("failed_count"),
                )
                .where(
                    BackgroundTaskRun.task_key.in_([run.task_key for run in issue_runs]),
                    BackgroundTaskRun.state == "failed",
                    BackgroundTaskRun.created_at >= since,
                )
                .group_by(BackgroundTaskRun.task_key)
            )
        }

        items = [
            TaskRunAttentionResource(
                task_key=run.task_key,
                task_name=run.task_name,
                latest_run=cls.to_task_run_resource(run),
                failed_count_7d=failed_counts.get(run.task_key, 0),
                last_issue_at=run.finished_at or run.started_at or run.created_at,
            )
            for run in issue_runs
        ]
        items.sort(key=lambda item: (item.last_issue_at, item.latest_run.id), reverse=True)
        return items[:limit]

    @classmethod
    def list_active_task_runs(cls) -> list[TaskRunResource]:
        query = (
            BackgroundTaskRun.select()
            .where(BackgroundTaskRun.state.in_(("pending", "running")))
            .order_by(BackgroundTaskRun.started_at.desc(), BackgroundTaskRun.id.desc())
        )
        return [cls.to_task_run_resource(item) for item in query]

    @classmethod
    def get_task_run(cls, task_run_id: int) -> TaskRunResource:
        return cls.to_task_run_resource(
            require_by_id(BackgroundTaskRun, task_run_id, "task_run")
        )

    @staticmethod
    def latest_task_runs_by_keys(task_keys: Iterable[str]) -> dict[str, BackgroundTaskRun]:
        keys = list(task_keys)
        if not keys:
            return {}
        latest_ids = (
            BackgroundTaskRun.select(peewee.fn.MAX(BackgroundTaskRun.id))
            .where(BackgroundTaskRun.task_key.in_(keys))
            .group_by(BackgroundTaskRun.task_key)
        )
        rows = BackgroundTaskRun.select().where(BackgroundTaskRun.id.in_(latest_ids))
        return {row.task_key: row for row in rows}
