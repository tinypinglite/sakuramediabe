"""用户批量操作的队列任务执行器。

每笔提交直接创建一行 pending 任务（不占 mutex），由专属 ``batch`` 单并发道按提交
顺序串行领取执行；后来的批量操作自然排队，不存在并发写争抢。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from src.common.errors import ApiError
from src.i18n import translate
from src.schema.system.batch_operations import (
    BatchOperationAcceptedResponse,
    BatchOperationRequest,
    BatchOperationType,
)
from src.service.system.activity import task_runs

BATCH_OPERATION_TASK_KEY = "batch_operation"

# 操作名的语言包 key 以枚举值为 slug，新增操作类型只需同步补语言包。
OPERATION_LABEL_KEYS: dict[BatchOperationType, str] = {
    operation: f"tasks.batch_operation.operation.{operation.value}"
    for operation in BatchOperationType
}


def operation_label(operation: BatchOperationType) -> str:
    """按当前语言取操作名；任务名写时落库，之后不再重译。"""
    return translate(OPERATION_LABEL_KEYS[operation])


def enqueue(request: BatchOperationRequest) -> BatchOperationAcceptedResponse:
    task = task_runs.create_task_run(
        task_key=BATCH_OPERATION_TASK_KEY,
        task_name=operation_label(request.operation),
        trigger_type="manual",
        params=request.model_dump(mode="json"),
    )
    return BatchOperationAcceptedResponse(
        task_run_id=task.id,
        task_key=task.task_key,
        state=task.state,
    )


def _failure_message(exc: Exception) -> str:
    if isinstance(exc, ApiError):
        return exc.message
    message = str(exc).strip()
    return message or exc.__class__.__name__


def _build_action(request: BatchOperationRequest) -> Callable[[int], None]:
    operation = request.operation
    collection_id = request.target_collection_id
    if operation is BatchOperationType.MEDIA_DELETE:
        from src.service.playback import media_service

        excluded_media_ids = frozenset(request.ids)
        return lambda media_id: media_service.delete_media(
            media_id,
            migration_excluded_media_ids=excluded_media_ids,
        )
    if operation is BatchOperationType.CLIP_DELETE:
        from src.service.playback import media_clip_service

        return media_clip_service.delete_clip
    if operation is BatchOperationType.MEDIA_POINT_DELETE:
        from src.service.playback import media_point_service

        return media_point_service.delete_point_by_id
    if operation is BatchOperationType.VIDEO_DELETE:
        from src.service.videos import video_item_service

        return video_item_service.delete_video
    if operation is BatchOperationType.CLIP_COLLECTION_ADD:
        from src.service.collections import clip_collection_service

        return lambda clip_id: clip_collection_service.add_clip(collection_id, clip_id)
    if operation is BatchOperationType.CLIP_COLLECTION_REMOVE:
        from src.service.collections import clip_collection_service

        return lambda clip_id: clip_collection_service.remove_clip(
            collection_id, clip_id
        )
    if operation is BatchOperationType.MOMENT_COLLECTION_ADD:
        from src.service.collections import moment_collection_service

        return lambda point_id: moment_collection_service.add_point(
            collection_id, point_id
        )
    if operation is BatchOperationType.MOMENT_COLLECTION_REMOVE:
        from src.service.collections import moment_collection_service

        return lambda point_id: moment_collection_service.remove_point(
            collection_id, point_id
        )
    if operation is BatchOperationType.VIDEO_COLLECTION_ADD:
        from src.service.videos import video_collection_service

        return lambda video_id: video_collection_service.add_video(
            collection_id, video_id
        )
    if operation is BatchOperationType.VIDEO_COLLECTION_REMOVE:
        from src.service.videos import video_collection_service

        return lambda video_id: video_collection_service.remove_videos(
            collection_id, [video_id]
        )
    if operation is BatchOperationType.DOWNLOAD_TASK_DELETE:
        from src.service.transfers.downloads import task_service

        delete_files = request.delete_files
        return lambda task_id: task_service.delete_task(
            task_id, delete_files=delete_files
        )
    raise ApiError(422, "unsupported_batch_operation", "不支持的批量操作类型")


def execute(reporter, params: dict[str, Any]) -> dict[str, Any]:
    """逐项执行；单条失败只记入 failed 清单，不中断剩余项。"""
    request = BatchOperationRequest.model_validate(params)
    action = _build_action(request)
    label = operation_label(request.operation)
    failed: list[dict[str, Any]] = []
    succeeded = 0
    total = len(request.ids)
    for index, item_id in enumerate(request.ids, start=1):
        try:
            action(item_id)
            succeeded += 1
        except Exception as exc:
            failed.append({"id": item_id, "message": _failure_message(exc)})
        reporter.emit(
            current=index,
            total=total,
            text=translate(
                "tasks.batch_operation.progress.running",
                operation=label,
                current=index,
                total=total,
            ),
        )
    return {
        "operation": request.operation.value,
        "total": total,
        "succeeded_count": succeeded,
        "failed_count": len(failed),
        "failed": failed,
    }
