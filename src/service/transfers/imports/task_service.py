"""后台媒体库导入任务：入队、批量执行、失败项人工重试与中断恢复。"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import peewee
from loguru import logger

from src.common.errors import ApiError
from src.common.media_import_status import (
    FAILURE_REASON_METADATA_AUTH_FAILED,
    FAILURE_REASON_METADATA_AUTH_REQUIRED,
    FAILURE_REASON_METADATA_FETCH_FAILED,
    FAILURE_REASON_MOVIE_NUMBER_NOT_FOUND,
    IMPORT_STATUS_COMPLETED,
    IMPORT_STATUS_FAILED,
    IMPORT_STATUS_PENDING,
    IMPORT_STATUS_RUNNING,
    IMPORT_STATUS_SKIPPED,
)
from src.common.utils import safe_int
from src.i18n import translate
from src.model import BackgroundTaskRun, DownloadTask, MediaLibrary, get_database
from src.schema.common.pagination import PageResponse
from src.schema.system.activity import NotificationResource
from src.schema.transfers.media_import import (
    ImportAcceptedResponse,
    ImportFailedItemResource,
    ImportMetadataSearchResponse,
    ImportRequest,
    ImportTaskRunResource,
)
from src.service.helpers import validate_page
from src.service.playback.provider_helpers import library_import_scope_key
from src.service.system.activity import NotificationDraft, notifications, task_runs
from src.service.system.activity.task_text import has_failed_summary

IMPORT_TASK_KEY = "library_import"
MANUAL_SEARCH_FAILURE_REASONS = frozenset(
    {
        FAILURE_REASON_MOVIE_NUMBER_NOT_FOUND,
        FAILURE_REASON_METADATA_FETCH_FAILED,
        FAILURE_REASON_METADATA_AUTH_REQUIRED,
        FAILURE_REASON_METADATA_AUTH_FAILED,
    }
)


def create_new_media_reminder(
    *,
    movie_items: list[dict[str, Any]],
    related_task_run_id: int | None = None,
) -> NotificationResource | None:
    """汇总本次导入新增影片，避免按影片逐条刷通知。"""
    unique_items: list[dict[str, Any]] = []
    seen_movie_numbers: set[str] = set()
    for item in movie_items:
        movie_number = str(item.get("movie_number") or "").strip()
        if not movie_number or movie_number in seen_movie_numbers:
            continue
        seen_movie_numbers.add(movie_number)
        unique_items.append(item)
    if not unique_items:
        return None

    first_item = unique_items[0]
    related_resource_id = first_item.get("movie_id") or first_item.get("id")
    draft = NotificationDraft(
        category="reminder",
        title=translate("notifications.new_media.title"),
        content=translate("notifications.new_media.content", count=len(unique_items)),
        related_task_run_id=related_task_run_id,
        related_resource_type="movie",
        related_resource_id=related_resource_id,
    )
    if related_task_run_id is None:
        # 保留通用入口的旧行为；下载导入链路始终会提供 task run。
        return notifications.create_notification(draft)
    return notifications.create_notification_once(
        replace(
            draft,
            event_type="download_import_new_media",
            dedupe_key=f"download_import_new_media:task_run:{related_task_run_id}",
            resource_type="background_task_run",
            resource_id=related_task_run_id,
        )
    )


def _require_import_library(library_id: int) -> MediaLibrary:
    library = MediaLibrary.get_or_none(MediaLibrary.id == library_id)
    if library is None:
        raise ApiError(404, "media_library_not_found", "媒体库不存在")
    if library.provider_key == "":
        raise ApiError(422, "invalid_media_library_provider", "媒体库缺少 provider_key")
    if library.library_mode != "managed":
        raise ApiError(
            422,
            "media_library_mode_unsupported",
            "手动导入仅支持托管媒体库，外部目录请通过扫描媒体库同步",
            {"library_id": library.id, "library_mode": library.library_mode},
        )
    return library


def _set_download_status(download_task_id: int | None, status: str) -> None:
    if download_task_id is None:
        return
    DownloadTask.update(import_status=status).where(
        DownloadTask.id == download_task_id
    ).execute()


def _require_import_task_run(
    task_run_id: int, *, for_update: bool = False
) -> BackgroundTaskRun:
    query = BackgroundTaskRun.select().where(BackgroundTaskRun.id == task_run_id)
    if for_update:
        query = query.for_update()
    task_run = query.get_or_none()
    if task_run is None or task_run.task_key != IMPORT_TASK_KEY:
        raise ApiError(404, "import_task_not_found", "导入任务不存在")
    return task_run


def _find_failure_item(task_run: BackgroundTaskRun, item_id: str) -> dict[str, Any]:
    for item in (task_run.result_summary or {}).get("failed_files", []):
        if item.get("id") == item_id:
            return item
    raise ApiError(404, "failed_item_not_found", "导入失败项不存在")


def _can_manual_search(item: dict[str, Any]) -> bool:
    return (
        item.get("state", "pending") == "pending"
        and item.get("is_video") is True
        and item.get("media_kind") == "jav"
        and item.get("reason") in MANUAL_SEARCH_FAILURE_REASONS
    )


def _ensure_searchable_failure_item(
    task_run: BackgroundTaskRun, item: dict[str, Any]
) -> None:
    if task_run.state not in {"completed", "failed"}:
        raise ApiError(409, "import_task_not_finished", "导入任务尚未完成")
    if item.get("state", "pending") != "pending":
        raise ApiError(409, "failed_item_not_pending", "失败项当前不在待处理状态")
    if not _can_manual_search(item):
        raise ApiError(409, "failed_item_search_unavailable", "该失败项不支持手动元数据搜索")


def _failure_item_resource(item: dict[str, Any]) -> ImportFailedItemResource:
    return ImportFailedItemResource(
        id=item["id"],
        relative_path=item["relative_path"],
        size_bytes=item["size_bytes"],
        is_video=item["is_video"],
        reason=item["reason"],
        detail=item["detail"],
        kind=item["kind"],
        state=item["state"],
        retry_task_run_id=item["retry_task_run_id"],
        resolved_movie_id=item["resolved_movie_id"],
        resolved_media_id=item["resolved_media_id"],
        last_retry_error=item["last_retry_error"],
        can_manual_search=_can_manual_search(item),
    )


def _replace_failure_item(
    task_run: BackgroundTaskRun,
    item_id: str,
    changes: dict[str, Any],
) -> None:
    """在已锁定的任务行上替换失败项并保存；找不到即 404。"""
    raw_items = (task_run.result_summary or {}).get("failed_files", [])
    updated_items = []
    replaced = False
    for item in raw_items:
        if item.get("id") == item_id:
            updated_items.append({**item, **changes})
            replaced = True
        else:
            updated_items.append(item)
    if not replaced:
        raise ApiError(404, "failed_item_not_found", "导入失败项不存在")
    summary = dict(task_run.result_summary or {})
    summary["failed_files"] = updated_items
    task_run.result_summary = summary
    task_run.save(only=[BackgroundTaskRun.result_summary])


def _update_failure_item(task_run_id: int, item_id: str, **changes) -> None:
    with get_database().atomic():
        task_run = _require_import_task_run(task_run_id, for_update=True)
        _replace_failure_item(task_run, item_id, changes)


def enqueue(
    request: ImportRequest,
    *,
    trigger_type: str = "manual",
    download_task_id: int | None = None,
    task_name: str | None = None,
    plugin_id: str | None = None,
    allowed_download_statuses: set[str] | None = None,
) -> ImportAcceptedResponse:
    from src.service.transfers.imports import import_service

    library = _require_import_library(request.library_id)
    import_service.validate_import_source(
        library,
        source_ref=request.source_ref,
        source_disposition=request.source_disposition,
    )
    scope_key = library_import_scope_key(library=library)
    default_task_name = translate(
        "tasks.library_import.title.jav_import"
        if request.media_kind == "jav"
        else "tasks.library_import.title.video_import"
    )
    with get_database().atomic():
        download_task = None
        if download_task_id is not None:
            # 锁定下载任务再裁决，避免并发提交为同一任务建出两个导入任务。
            download_task = (
                DownloadTask.select()
                .where(DownloadTask.id == download_task_id)
                .for_update()
                .get_or_none()
            )
            if download_task is None:
                raise ApiError(404, "download_task_not_found", "下载任务不存在")
            if (
                allowed_download_statuses is not None
                and download_task.import_status not in allowed_download_statuses
            ):
                raise ApiError(
                    409,
                    "download_task_import_conflict",
                    "该任务的导入已完成或正在进行",
                    {
                        "task_id": download_task.id,
                        "import_status": download_task.import_status,
                    },
                )
        params = request.model_dump()
        params["library_name"] = library.name
        params["download_task_id"] = download_task_id
        if plugin_id is not None:
            # 归属标记只给插件门面回读自己的任务用，不参与导入语义。
            params["plugin_id"] = plugin_id
        if download_task is not None:
            # 下载任务导入只认准该任务的目标番号，资源包里的其它番号一律忽略。
            params["target_movie_number"] = (
                download_task.movie if request.media_kind == "jav" else None
            )
        task_run = task_runs.create_task_run(
            task_key=IMPORT_TASK_KEY,
            task_name=task_name or default_task_name,
            trigger_type=trigger_type,
            scope_key=scope_key,
            params=params,
        )
        if download_task is not None:
            DownloadTask.update(
                import_status=IMPORT_STATUS_RUNNING,
                import_task_run=task_run,
            ).where(DownloadTask.id == download_task.id).execute()
    from src.service.system.task_queue_service import notify_lane_work

    notify_lane_work(IMPORT_TASK_KEY)
    return ImportAcceptedResponse(
        task_run_id=task_run.id,
        task_key=task_run.task_key,
        state=task_run.state,
    )


def build_download_import_request(task: DownloadTask) -> ImportRequest:
    """按任务持久化的真实类型/合集/源处置构造导入请求。

    自动导入、批量重导与单任务重导共用本函数，避免三处各自推断媒体类型。
    """
    media_kind = task.media_kind or "jav"
    return ImportRequest(
        media_kind=media_kind,
        library_id=task.client.library_id,
        source_ref=task.completed_source_ref,
        source_disposition=(
            "delete_after_commit" if task.delete_source_after_import else "keep"
        ),
        collection_id=task.collection_id if media_kind == "video" else None,
    )


def enqueue_batch(
    download_tasks: list[DownloadTask],
    *,
    trigger_type: str = "internal",
    allowed_statuses: set[str] | None = None,
) -> None:
    if not download_tasks:
        raise ValueError("download_tasks must not be empty")
    library_ids = {task.client.library_id for task in download_tasks}
    if len(library_ids) != 1:
        raise ValueError("download_tasks must belong to one media library")
    if allowed_statuses is None:
        allowed_statuses = {IMPORT_STATUS_PENDING}
    library = _require_import_library(next(iter(library_ids)))
    batch_items = []
    for task in download_tasks:
        request = build_download_import_request(task)
        batch_items.append(
            {
                "download_task_id": int(task.id),
                **request.model_dump(),
                # 下载任务导入只认准该任务的目标番号，资源包里的其它番号一律忽略。
                "target_movie_number": (
                    task.movie if request.media_kind == "jav" else None
                ),
            }
        )
    params = {"download_tasks": batch_items, "library_id": library.id}
    scope_key = library_import_scope_key(library=library)
    name_key = (
        "tasks.library_import.title.download_reimport"
        if trigger_type == "manual"
        else "tasks.library_import.title.download_continuous_import"
    )
    task_name = translate(name_key, count=len(batch_items))
    with get_database().atomic():
        task_run = task_runs.create_task_run(
            task_key=IMPORT_TASK_KEY,
            task_name=task_name,
            trigger_type=trigger_type,
            scope_key=scope_key,
            params=params,
        )
        updated_count = (
            DownloadTask.update(
                import_status=IMPORT_STATUS_RUNNING,
                import_task_run=task_run,
            )
            .where(
                DownloadTask.id.in_([task.id for task in download_tasks]),
                DownloadTask.import_status.in_(tuple(allowed_statuses)),
            )
            .execute()
        )
        if updated_count != len(download_tasks):
            raise ApiError(
                409,
                "download_task_import_conflict",
                "部分下载任务已被其它导入任务占用",
            )
    from src.service.system.task_queue_service import notify_lane_work

    notify_lane_work(IMPORT_TASK_KEY)


def _summary_int(summary: dict[str, Any], key: str) -> int:
    value = summary.get(key)
    if isinstance(value, bool):
        return 0
    return safe_int(value, default=0) or 0


def _normalized_non_blank_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _to_import_task_run_resource(
    task_run: BackgroundTaskRun,
    library_names: dict[int, str],
) -> ImportTaskRunResource:
    params = task_run.params if isinstance(task_run.params, dict) else {}
    summary = task_run.result_summary if isinstance(task_run.result_summary, dict) else {}
    raw_library_id = params.get("library_id")
    library_id = (
        None
        if isinstance(raw_library_id, bool)
        else safe_int(raw_library_id, default=None)
    )
    library_name = (
        library_names.get(library_id) if library_id is not None else None
    ) or _normalized_non_blank_str(params.get("library_name"))
    raw_disposition = params.get("source_disposition")
    source_disposition = (
        raw_disposition
        if raw_disposition in {"keep", "delete_after_commit", "in_place"}
        else "keep"
    )
    failed_files = [
        item
        for item in (summary.get("failed_files") or ())
        if isinstance(item, dict)
    ]
    unresolved_failed_file_count = sum(
        1
        for item in failed_files
        if item.get("kind") != "skipped" and item.get("state") != "resolved"
    )
    skipped_file_count = sum(
        1 for item in failed_files if item.get("kind") == "skipped"
    )
    return ImportTaskRunResource(
        id=task_run.id,
        task_name=task_run.task_name,
        media_kind="video" if params.get("media_kind") == "video" else "jav",
        library_id=library_id,
        library_name=library_name,
        source_label=_normalized_non_blank_str(params.get("source_label")),
        source_disposition=source_disposition,
        state=task_run.state,
        progress_current=task_run.progress_current,
        progress_total=task_run.progress_total,
        progress_text=task_run.progress_text,
        result_text=task_run.result_text,
        imported_count=_summary_int(summary, "imported_count"),
        skipped_count=_summary_int(summary, "skipped_count"),
        failed_count=_summary_int(summary, "failed_count"),
        unresolved_failed_file_count=unresolved_failed_file_count,
        skipped_file_count=skipped_file_count,
        has_warning=has_failed_summary(summary),
        error_message=task_run.error_message,
        started_at=task_run.started_at,
        finished_at=task_run.finished_at,
        created_at=task_run.created_at,
        updated_at=task_run.updated_at,
    )


def list_manual_imports(
    *,
    page: int = 1,
    page_size: int = 20,
    media_kind: str | None = None,
) -> PageResponse[ImportTaskRunResource]:
    """分页返回手动资源导入任务，排除下载自动/重导、失败项重试与插件导入。"""
    validate_page(page, page_size, error_code="invalid_pagination")
    params_jsonb = peewee.fn.NULLIF(
        peewee.fn.BTRIM(BackgroundTaskRun.params), ""
    ).cast("jsonb")
    media_kind_expr = peewee.fn.jsonb_extract_path_text(params_jsonb, "media_kind")
    media_kind_cond = (
        media_kind_expr == media_kind
        if media_kind is not None
        else media_kind_expr.in_(("jav", "video"))
    )
    state_rank = peewee.Case(
        None,
        (
            (BackgroundTaskRun.state == "running", 0),
            (BackgroundTaskRun.state == "pending", 1),
        ),
        2,
    )
    query = (
        BackgroundTaskRun.select()
        .where(
            (BackgroundTaskRun.task_key == IMPORT_TASK_KEY)
            & (BackgroundTaskRun.trigger_type == "manual")
            & BackgroundTaskRun.params.is_null(False)
            & media_kind_cond
            & peewee.fn.jsonb_extract_path_text(
                params_jsonb, "download_task_id"
            ).is_null(True)
            & peewee.fn.jsonb_extract_path_text(
                params_jsonb, "download_tasks"
            ).is_null(True)
            & (
                peewee.fn.COALESCE(
                    peewee.fn.jsonb_extract_path_text(params_jsonb, "mode"), ""
                )
                != "retry_failed_file"
            )
            & peewee.fn.jsonb_extract_path_text(params_jsonb, "plugin_id").is_null(
                True
            )
        )
        .order_by(state_rank.asc(), BackgroundTaskRun.id.desc())
    )
    total = query.count()
    rows = list(query.offset((page - 1) * page_size).limit(page_size))
    library_ids = {
        lib_id
        for row in rows
        if isinstance(row.params, dict)
        and not isinstance(row.params.get("library_id"), bool)
        and (lib_id := safe_int(row.params.get("library_id"), default=None)) is not None
    }
    library_names = (
        {
            lib.id: lib.name
            for lib in MediaLibrary.select(MediaLibrary.id, MediaLibrary.name).where(
                MediaLibrary.id.in_(list(library_ids))
            )
        }
        if library_ids
        else {}
    )
    return PageResponse[ImportTaskRunResource](
        items=[_to_import_task_run_resource(row, library_names) for row in rows],
        page=page,
        page_size=page_size,
        total=total,
    )


def list_failed_items(task_run_id: int) -> list[ImportFailedItemResource]:
    task_run = _require_import_task_run(task_run_id)
    raw_items = (task_run.result_summary or {}).get("failed_files", [])
    return [_failure_item_resource(item) for item in raw_items]


def search_failed_item(
    task_run_id: int,
    item_id: str,
    movie_number: str,
) -> ImportMetadataSearchResponse:
    from src.service.transfers.imports import metadata_search_service

    task_run = _require_import_task_run(task_run_id)
    item = _find_failure_item(task_run, item_id)
    _ensure_searchable_failure_item(task_run, item)
    return metadata_search_service.search_by_number(movie_number)


def enqueue_failed_item_retry(
    task_run_id: int,
    item_id: str,
    candidate_id: str,
) -> ImportAcceptedResponse:
    from src.service.transfers.imports import metadata_search_service

    # 入队即校验候选格式与插件启用状态，避免用户拿到一个必然失败的任务。
    metadata_search_service.resolve_candidate_reference(candidate_id)
    with get_database().atomic():
        task_run = _require_import_task_run(task_run_id, for_update=True)
        item = _find_failure_item(task_run, item_id)
        _ensure_searchable_failure_item(task_run, item)
        source_ref = item.get("source_ref")
        library_id = item.get("library_id")
        if not isinstance(source_ref, dict) or not source_ref or not library_id:
            raise ApiError(409, "failed_item_source_unavailable", "失败项的源文件信息已不可用")
        library = _require_import_library(library_id)
        scope_key = library_import_scope_key(library=library)
        params = {
            "mode": "retry_failed_file",
            "original_task_run_id": task_run.id,
            "failure_item_id": item_id,
            "failure_item": dict(item),
            "candidate_id": candidate_id,
        }
        retry_task_run = task_runs.create_task_run(
            task_key=IMPORT_TASK_KEY,
            task_name=translate("tasks.library_import.title.failed_item_retry"),
            trigger_type="manual",
            scope_key=scope_key,
            params=params,
        )
        _replace_failure_item(
            task_run,
            item_id,
            {
                "state": "queued",
                "retry_task_run_id": retry_task_run.id,
                "last_retry_error": None,
            },
        )
    from src.service.system.task_queue_service import notify_lane_work

    notify_lane_work(IMPORT_TASK_KEY)
    return ImportAcceptedResponse(
        task_run_id=retry_task_run.id,
        task_key=retry_task_run.task_key,
        state=retry_task_run.state,
    )


def _execute_single(
    reporter,
    params: dict,
    *,
    progress_callback,
    operation_namespace: str | None = None,
) -> dict:
    from src.service.transfers.imports.import_service import MediaImportService

    request = ImportRequest.model_validate(params)
    download_task_id = params.get("download_task_id")
    task_run_id = reporter.task_run_id
    target_movie_number = params.get("target_movie_number")
    logger.info(
        "Library import item started download_task_id={} library_id={} media_kind={}",
        download_task_id,
        request.library_id,
        request.media_kind,
    )
    try:
        result = MediaImportService().import_from_source(
            request.source_ref,
            request.library_id,
            media_kind=request.media_kind,
            source_disposition=request.source_disposition,
            collection_id=request.collection_id,
            progress_callback=progress_callback,
            operation_namespace=operation_namespace or f"task:{task_run_id}",
            target_movie_number=target_movie_number,
            download_task_id=download_task_id,
        )
    except Exception:
        _set_download_status(download_task_id, IMPORT_STATUS_FAILED)
        raise
    if result.failed_count:
        status = IMPORT_STATUS_FAILED
    elif result.imported_count:
        status = IMPORT_STATUS_COMPLETED
    else:
        status = IMPORT_STATUS_SKIPPED
    _set_download_status(download_task_id, status)
    summary = result.model_dump()
    if download_task_id is not None:
        summary["download_task_id"] = int(download_task_id)
    return summary


def _execute_batch(reporter, params: dict) -> dict:
    batch_items = params["download_tasks"]
    if not batch_items:
        raise ValueError("download_tasks must not be empty")
    total = len(batch_items)
    processed_count = failed_task_count = 0
    imported_count = skipped_count = failed_count = 0
    new_playable_movies = []
    created_video_ids = []
    failed_files = []
    reporter.emit(
        current=0,
        total=total,
        text=translate("tasks.library_import.progress.pending", count=total),
    )
    step = max(total // 20, 1)
    for item in batch_items:
        task_id = int(item["download_task_id"])
        try:
            result = _execute_single(
                reporter,
                item,
                progress_callback=None,
                operation_namespace=f"task:{reporter.task_run_id}:download:{task_id}",
            )
            imported_count += result.get("imported_count", 0)
            skipped_count += result.get("skipped_count", 0)
            failed_count += result.get("failed_count", 0)
            new_playable_movies.extend(result["new_playable_movies"])
            created_video_ids.extend(result.get("created_video_ids", []))
            failed_files.extend(result.get("failed_files", []))
            if result.get("failed_count", 0):
                failed_task_count += 1
        except Exception:
            failed_task_count += 1
            logger.exception(
                "Batch library import failed task_run_id={} download_task_id={}",
                reporter.task_run_id,
                task_id,
            )
        finally:
            processed_count += 1
            reporter.emit(
                current=processed_count,
                total=total,
                text=translate(
                    "tasks.library_import.progress.processed",
                    current=processed_count,
                    total=total,
                ),
            )
            if processed_count == 1 or processed_count % step == 0:
                logger.info(
                    "Library import progress processed={}/{} imported={} failed={} failed_tasks={}",
                    processed_count,
                    total,
                    imported_count,
                    failed_count,
                    failed_task_count,
                )
    return {
        "download_task_count": total,
        "processed_download_task_count": processed_count,
        "failed_download_task_count": failed_task_count,
        "imported_count": imported_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "new_playable_movies": new_playable_movies,
        "created_video_ids": created_video_ids,
        "failed_files": failed_files,
    }


def _execute_failed_item_retry(reporter, params: dict) -> dict:
    from src.service.transfers.imports.import_service import MediaImportService

    original_task_run_id = int(params["original_task_run_id"])
    failure_item_id = str(params["failure_item_id"])
    candidate_id = str(params["candidate_id"])
    reporter.emit(
        current=0,
        total=1,
        text=translate("tasks.library_import.progress.retrying"),
    )
    try:
        result = MediaImportService().retry_failed_file(
            params["failure_item"],
            candidate_id,
            operation_key=f"task:{reporter.task_run_id}:retry",
        )
    except Exception as exc:
        try:
            _update_failure_item(
                original_task_run_id,
                failure_item_id,
                state="pending",
                retry_task_run_id=reporter.task_run_id,
                last_retry_error=str(exc),
            )
        except Exception:
            logger.exception(
                "Failed to persist failed-item retry error original_task_run_id={} item_id={}",
                original_task_run_id,
                failure_item_id,
            )
        raise

    _update_failure_item(
        original_task_run_id,
        failure_item_id,
        state="resolved",
        retry_task_run_id=reporter.task_run_id,
        resolved_movie_id=result["movie_id"],
        resolved_media_id=result["media_id"],
        last_retry_error=None,
    )
    reporter.emit(
        current=1,
        total=1,
        text=translate("tasks.library_import.progress.retry_completed"),
        summary_patch={"imported_count": 1, "failed_count": 0},
    )
    return {
        **result,
        "original_task_run_id": original_task_run_id,
        "failure_item_id": failure_item_id,
        "candidate_id": candidate_id,
    }


def execute(reporter, params: dict) -> dict:
    if params.get("mode") == "retry_failed_file":
        logger.info("Library import started mode=retry_failed_file")
        result = _execute_failed_item_retry(reporter, params)
    elif "download_tasks" in params:
        logger.info(
            "Library import started mode=batch download_tasks={}",
            len(params["download_tasks"]),
        )
        result = _execute_batch(reporter, params)
    else:
        logger.info(
            "Library import started mode=single download_task_id={} library_id={}",
            params.get("download_task_id"),
            params.get("library_id"),
        )
        result = _execute_single(
            reporter, params, progress_callback=reporter.progress_callback
        )
    if (
        "download_tasks" in params or params.get("download_task_id") is not None
    ) and result["new_playable_movies"]:
        try:
            create_new_media_reminder(
                movie_items=result["new_playable_movies"],
                related_task_run_id=reporter.task_run_id,
            )
        except Exception as exc:
            logger.warning(
                "Create import reminder skipped task_run_id={} detail={}",
                reporter.task_run_id,
                exc,
            )
    return result


def _restore_failure_item(
    original_task_run_id: int | None,
    item_id: str | None,
    retry_task_run_id: int,
    error_message: str | None,
) -> int:
    if not original_task_run_id or not item_id:
        return 0
    with get_database().atomic():
        task_run = (
            BackgroundTaskRun.select()
            .where(BackgroundTaskRun.id == original_task_run_id)
            .for_update()
            .get_or_none()
        )
        if task_run is None or task_run.task_key != IMPORT_TASK_KEY:
            return 0
        summary = dict(task_run.result_summary or {})
        raw_items = summary.get("failed_files", [])
        updated_items = []
        restored = 0
        for item in raw_items:
            if (
                item.get("id") == item_id
                and item.get("state") == "queued"
                and item.get("retry_task_run_id") == retry_task_run_id
            ):
                updated_items.append(
                    {
                        **item,
                        "state": "pending",
                        "last_retry_error": item.get("last_retry_error")
                        or error_message
                        or translate("tasks.library_import.progress.retry_interrupted"),
                    }
                )
                restored = 1
            else:
                updated_items.append(item)
        if not restored:
            return 0
        summary["failed_files"] = updated_items
        task_run.result_summary = summary
        task_run.save(only=[BackgroundTaskRun.result_summary])
        return 1


def _restore_interrupted_failure_item_retries() -> int:
    """重试任务被中断时失败项会停在 queued；只扫描含重试标记的 failed 任务把状态放回 pending。"""
    restored = 0
    retry_runs = BackgroundTaskRun.select(
        BackgroundTaskRun.id,
        BackgroundTaskRun.params,
        BackgroundTaskRun.error_message,
    ).where(
        (BackgroundTaskRun.task_key == IMPORT_TASK_KEY)
        & (BackgroundTaskRun.state == "failed")
        & BackgroundTaskRun.params.cast("TEXT").contains('"retry_failed_file"')
    )
    for task_run in retry_runs:
        params = task_run.params or {}
        if params.get("mode") != "retry_failed_file":
            continue
        restored += _restore_failure_item(
            params.get("original_task_run_id"),
            params.get("failure_item_id"),
            task_run.id,
            task_run.error_message,
        )
    return restored


def has_interrupted_downloads() -> bool:
    """只读探测是否存在关联到失败导入任务的残留 running 下载记录。"""
    failed_runs = BackgroundTaskRun.select(BackgroundTaskRun.id).where(
        (BackgroundTaskRun.task_key == IMPORT_TASK_KEY)
        & (BackgroundTaskRun.state == "failed")
    )
    return (
        DownloadTask.select(DownloadTask.id)
        .where(
            (DownloadTask.import_status == IMPORT_STATUS_RUNNING)
            & DownloadTask.import_task_run.in_(failed_runs)
        )
        .exists()
    )


def recover_interrupted_downloads(*, include_failed_item_retries: bool = True) -> int:
    failed_runs = BackgroundTaskRun.select(BackgroundTaskRun.id).where(
        (BackgroundTaskRun.task_key == IMPORT_TASK_KEY)
        & (BackgroundTaskRun.state == "failed")
    )
    recovered = DownloadTask.update(import_status=IMPORT_STATUS_PENDING).where(
        (DownloadTask.import_status == IMPORT_STATUS_RUNNING)
        & DownloadTask.import_task_run.in_(failed_runs)
    ).execute()
    if include_failed_item_retries:
        restored = _restore_interrupted_failure_item_retries()
        if restored:
            logger.info("Restored interrupted failed-item retries count={}", restored)
    return recovered
