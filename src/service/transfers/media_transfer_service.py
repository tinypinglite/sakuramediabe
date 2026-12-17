"""将已有媒体文件在媒体库之间迁移（两阶段：stage → switch → finalize → cleanup）。"""

from __future__ import annotations

import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from loguru import logger
from peewee import DatabaseError

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.common.utils import is_safe_file_name
from src.config.config import settings
from src.model import BackgroundTaskRun, Media, MediaLibrary, get_database
from src.plugins.operation_lock import plugin_operation_lock
from src.plugins.provider_protocol import (
    TRANSFER_SKIP_REASONS,
    ImportPlacement,
    MediaTransferSourceInfo,
    ProviderOperationError,
    ProviderUnavailableError,
    StagedMediaTransfer,
    supports_media_transfer_source,
    supports_media_transfer_source_cleanup,
    supports_media_transfer_target,
)
from src.schema.transfers.media_transfer import (
    MediaStorageTransferAcceptedResponse,
    MediaStorageTransferCandidatesRequest,
    MediaStorageTransferCandidatesResponse,
    MediaStorageTransferFileResource,
    MediaStorageTransferLibraryResource,
    MediaStorageTransferRequest,
    MediaStorageTransferResult,
)
from src.service.playback.operation_locks import (
    LIBRARY_LOCK,
    MEDIA_LOCK,
    MediaOperationBusy,
    media_operation_lock,
)
from src.service.playback.provider_helpers import (
    library_import_scope_key,
    media_handle_for,
    normalize_content_hashes,
    storage_provider,
)
from src.service.system.activity import task_runs

MEDIA_TRANSFER_TASK_KEY = "media_storage_transfer"
STAGE_TRANSFER_ATTEMPTS = 3
STAGE_TRANSFER_RETRY_DELAYS = (0.5, 1.0)


class _BatchFatalError(Exception):
    """致命错误（鉴权失效/提供方不可用/数据库异常），终止整批剩余文件。"""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _storage_for(library: MediaLibrary):
    return storage_provider(library, include_details=False)


def _require_source_capability(source) -> None:
    if not supports_media_transfer_source(
        source
    ) or not supports_media_transfer_source_cleanup(source):
        raise ApiError(422, "media_transfer_source_unsupported", "源媒体库不支持迁移")


def _require_capabilities(source, target) -> None:
    _require_source_capability(source)
    if not supports_media_transfer_target(target):
        raise ApiError(422, "media_transfer_target_unsupported", "目标媒体库不支持迁移")


def _validated_source(media_ids: list[int]) -> tuple[list[Media], MediaLibrary]:
    source_rows = {
        media.id: media for media in Media.select().where(Media.id.in_(media_ids))
    }
    if len(source_rows) != len(media_ids):
        raise ApiError(404, "media_transfer_source_not_found", "部分源媒体不存在")
    medias = [source_rows[media_id] for media_id in media_ids]
    if any(not media.valid for media in medias):
        raise ApiError(422, "media_transfer_source_invalid", "源媒体包含无效文件")
    if any(media.match_status != Media.MATCH_STATUS_MATCHED for media in medias):
        raise ApiError(
            422,
            "media_transfer_source_unmatched",
            "未匹配或已忽略的媒体不支持跨库迁移，请先完成番号匹配",
        )
    source_library_ids = {media.library_id for media in medias}
    if len(source_library_ids) != 1:
        raise ApiError(
            422,
            "media_transfer_source_library_mismatch",
            "源媒体必须属于同一媒体库",
        )
    source_library = MediaLibrary.get_by_id(next(iter(source_library_ids)))
    if source_library.library_mode != "managed":
        raise ApiError(
            422,
            "media_transfer_source_external_scan_forbidden",
            "外部扫描媒体库不支持跨库迁出",
            {"library_id": source_library.id},
        )
    return medias, source_library


def _validated_request(
    request: MediaStorageTransferRequest,
) -> tuple[list[Media], MediaLibrary, MediaLibrary]:
    medias, source_library = _validated_source(request.media_ids)
    target_library = MediaLibrary.get_or_none(
        MediaLibrary.id == request.target_library_id
    )
    if target_library is None:
        raise ApiError(
            404, "media_transfer_target_library_not_found", "目标媒体库不存在"
        )
    if target_library.id == source_library.id:
        raise ApiError(422, "media_transfer_same_library", "源和目标媒体库不能相同")
    if target_library.library_mode != "managed":
        raise ApiError(
            422,
            "media_transfer_target_mode_unsupported",
            "仅允许迁移至托管媒体库，外部扫描库为只读目录",
            {"target_library_id": target_library.id},
        )
    return medias, source_library, target_library


def _placement_for(media: Media) -> str:
    if not is_safe_file_name(media.file_name):
        raise RuntimeError("media_transfer_source_file_name_invalid")
    if media.movie_number is not None:
        return f"jav/{media.movie_number}/{media.file_name}"
    return f"videos/{media.file_name}"


def _validate_source(
    source: object,
    *,
    expected_file_name: str,
    expected_size_bytes: int,
) -> None:
    info = getattr(source, "info", None)
    if not isinstance(info, MediaTransferSourceInfo):
        raise TypeError("media_transfer_source_invalid_info")
    if (
        info.file_name != expected_file_name
        or info.size_bytes < 0
        or info.size_bytes != expected_size_bytes
    ):
        raise RuntimeError("media_transfer_source_snapshot_mismatch")
    try:
        normalize_content_hashes(info, strict=True)
    except TypeError as exc:
        raise TypeError("media_transfer_source_invalid_hashes") from exc


def _persist_source_hashes(media: Media, info: MediaTransferSourceInfo) -> None:
    fields = normalize_content_hashes(info, strict=True)
    if not fields or all(getattr(media, name) == value for name, value in fields.items()):
        return
    for name, value in fields.items():
        setattr(media, name, value)
    # 哈希缓存不是用户可见的媒体修改，不推进 updated_at 改变列表排序。
    Media.update(**fields).where(Media.id == media.id).execute()


def _validate_staged(
    staged: StagedMediaTransfer,
    *,
    expected_file_name: str,
    source_size_bytes: int,
) -> None:
    if staged.status != "staged":
        raise RuntimeError("media_transfer_provider_invalid_status")
    if not isinstance(staged.storage_ref, dict) or not staged.storage_ref:
        raise RuntimeError("media_transfer_provider_missing_storage_ref")
    if not isinstance(staged.receipt, dict) or not staged.receipt:
        raise RuntimeError("media_transfer_provider_missing_receipt")
    if not is_safe_file_name(staged.file_name) or staged.file_name != expected_file_name:
        raise RuntimeError("media_transfer_provider_invalid_file_name")
    if staged.size_bytes != source_size_bytes:
        raise RuntimeError("media_transfer_provider_invalid_size")


_PROGRESS_SAVE_INTERVAL_SECONDS = 2.0


def _save_progress(
    task_id: int,
    summary: dict[str, Any],
    *,
    completed: int,
    reporter=None,
) -> None:
    files = summary.get("files") or []
    summary["unexecuted_media_ids"] = [item["media_id"] for item in files[completed:]]
    BackgroundTaskRun.update(
        result_summary=summary,
        progress_current=completed,
        progress_total=len(files),
    ).where(BackgroundTaskRun.id == task_id).execute()
    if reporter is not None:
        reporter.summary = summary


def _persist_progress(
    task_id: int,
    summary: dict[str, Any],
    *,
    completed: int,
    reporter=None,
    throttle_state: dict[str, Any] | None = None,
    force: bool = True,
) -> None:
    files = summary.get("files") or []
    summary["unexecuted_media_ids"] = [item["media_id"] for item in files[completed:]]
    if reporter is not None:
        reporter.summary = summary
    if throttle_state is not None and not force:
        now = time.monotonic()
        if now - throttle_state["last_saved_at"] < _PROGRESS_SAVE_INTERVAL_SECONDS:
            throttle_state["dirty_completed"] = completed
            return
        throttle_state["last_saved_at"] = now
        throttle_state["dirty_completed"] = None
    elif throttle_state is not None:
        throttle_state["last_saved_at"] = time.monotonic()
        throttle_state["dirty_completed"] = None
    _save_progress(task_id, summary, completed=completed, reporter=reporter)


def _record_issue(
    summary: dict[str, Any],
    index: int,
    *,
    media_id: int,
    reason_code: str,
    switched: bool = False,
) -> None:
    count_key = "cleanup_incomplete_count" if switched else "failed_count"
    status = "cleanup_incomplete" if switched else "failed"
    summary[count_key] = summary.get(count_key, 0) + 1
    summary["issues"] = [
        *summary.get("issues", []),
        {
            "media_id": media_id,
            "reason_code": reason_code,
            "target_committed": switched,
        },
    ]
    summary["files"][index].update(
        status=status,
        reason_code=reason_code,
        target_committed=switched,
    )
    summary["reason_code"] = reason_code


def _mark_remaining_unexecuted(summary: dict[str, Any], start_index: int) -> None:
    for item in (summary.get("files") or [])[start_index:]:
        if item.get("status") == "pending":
            item.update(status="unexecuted", reason_code=None, target_committed=False)


def _stage_transfer_with_retry(
    *,
    task_id: int,
    media_id: int,
    index: int,
    source,
    target_storage,
    placement: ImportPlacement,
) -> StagedMediaTransfer:
    operation_key = f"task:{task_id}:{index + 1}"
    for attempt in range(1, STAGE_TRANSFER_ATTEMPTS + 1):
        try:
            return target_storage.stage_transfer(
                source=source,
                placement=placement,
                operation_key=operation_key,
            )
        except ProviderOperationError as exc:
            if (
                exc.code != "unavailable"
                or not exc.retryable
                or attempt >= STAGE_TRANSFER_ATTEMPTS
            ):
                raise
            delay = STAGE_TRANSFER_RETRY_DELAYS[attempt - 1]
            logger.warning(
                "Media storage transfer stage retry task_run_id={} media_id={} attempt={}/{} delay_seconds={} error_code={}",
                task_id,
                media_id,
                attempt,
                STAGE_TRANSFER_ATTEMPTS,
                delay,
                exc.code,
            )
            time.sleep(delay)
    raise AssertionError("unreachable stage transfer retry state")


def _is_batch_fatal(exc: Exception) -> bool:
    if isinstance(exc, ProviderUnavailableError | DatabaseError):
        return True
    if isinstance(exc, RuntimeError) and str(exc) == "media_operation_connection_lost":
        return True
    if isinstance(exc, ProviderOperationError):
        return exc.code == "authentication_failed"
    return isinstance(exc, ApiError) and exc.status_code != 409


def _transfer_single_media(
    *,
    task_id: int,
    index: int,
    media_id: int,
    source_id: int,
    source_storage,
    target_library: MediaLibrary,
    target_storage,
    summary: dict[str, Any],
    reporter,
    source_is_managed: bool = True,
    throttle_state: dict[str, Any] | None = None,
) -> None:
    """在单媒体锁内执行一条媒体的两阶段迁移（stage → switch → finalize → cleanup）。"""
    with ExitStack() as item_scope:
        try:
            check_connection = item_scope.enter_context(
                media_operation_lock(MEDIA_LOCK, media_id)
            )
        except MediaOperationBusy:
            _record_issue(summary, index, media_id=media_id, reason_code="media_busy")
            _persist_progress(
                task_id,
                summary,
                completed=index + 1,
                reporter=reporter,
                throttle_state=throttle_state,
                force=True,
            )
            logger.info(
                "Media storage transfer skipped busy media task_run_id={} media_id={}",
                task_id,
                media_id,
            )
            return

        media = Media.get_or_none(Media.id == media_id)
        if media is None or not media.valid or media.library_id != source_id:
            _record_issue(
                summary, index, media_id=media_id, reason_code="media_unavailable"
            )
            _persist_progress(
                task_id,
                summary,
                completed=index + 1,
                reporter=reporter,
                throttle_state=throttle_state,
                force=True,
            )
            return

        original = media_handle_for(media)
        staged: StagedMediaTransfer | None = None
        switch_attempted = False
        switched = False
        skip_reason: str | None = None
        phase_reason = "media_unavailable"
        try:
            with source_storage.open_transfer_source(media=original) as source:
                _validate_source(
                    source,
                    expected_file_name=media.file_name,
                    expected_size_bytes=media.file_size_bytes,
                )
                _persist_source_hashes(media, source.info)
                phase_reason = "stage_failed"
                staged = _stage_transfer_with_retry(
                    task_id=task_id,
                    media_id=media_id,
                    index=index,
                    source=source,
                    target_storage=target_storage,
                    placement=ImportPlacement(relative_path=_placement_for(media)),
                )
                if not isinstance(staged, StagedMediaTransfer):
                    raise TypeError("invalid transfer response")
                if staged.status == "not_available":
                    raw_reason = getattr(staged, "reason_code", None)
                    skip_reason = (
                        raw_reason
                        if isinstance(raw_reason, str)
                        and raw_reason in TRANSFER_SKIP_REASONS
                        else "target_not_available"
                    )
                else:
                    _validate_staged(
                        staged,
                        expected_file_name=original.file_name,
                        source_size_bytes=source.info.size_bytes,
                    )
                    phase_reason = "source_changed"
                    source.assert_unchanged()
                    phase_reason = "switch_failed"
                    check_connection()
                    # 先置标记再更新库，避免提交成功但 ACK 丢失时误删目标文件。
                    switch_attempted = True
                    updated = (
                        Media.update(
                            library=target_library.id,
                            storage_ref=staged.storage_ref,
                            file_name=staged.file_name,
                            file_size_bytes=staged.size_bytes,
                            import_source_identity=None,
                            scan_root_key=None,
                            relative_path=None,
                            folder_path=None,
                            external_file_id=None,
                            nfo_fingerprint=None,
                            updated_at=utc_now_for_db(),
                        )
                        .where(
                            Media.id == media.id,
                            Media.library == source_id,
                            Media.valid == True,
                        )
                        .execute()
                    )
                    if updated != 1:
                        raise RuntimeError("media_transfer_source_changed")
                    switched = True
                    phase_reason = "target_verification_failed"
                    target_storage.finalize_transfer(receipt=staged.receipt)
                    phase_reason = "source_cleanup_failed"
                    if source_is_managed:
                        source_storage.cleanup_transfer_source(
                            media=original, source=source
                        )
        except Exception as exc:
            if (
                not switch_attempted
                and isinstance(staged, StagedMediaTransfer)
                and staged.status == "staged"
                and staged.receipt
            ):
                try:
                    target_storage.abort_transfer(receipt=staged.receipt)
                except Exception:
                    logger.warning(
                        "媒体迁移补偿未完成 task_run_id={} media_id={}",
                        task_id,
                        media_id,
                    )
            _record_issue(
                summary,
                index,
                media_id=media_id,
                reason_code=phase_reason,
                switched=switched,
            )
            if _is_batch_fatal(exc):
                _mark_remaining_unexecuted(summary, index + 1)
                _persist_progress(
                    task_id,
                    summary,
                    completed=index + 1,
                    reporter=reporter,
                    throttle_state=throttle_state,
                    force=True,
                )
                raise _BatchFatalError(phase_reason) from exc
            _persist_progress(
                task_id,
                summary,
                completed=index + 1,
                reporter=reporter,
                throttle_state=throttle_state,
                force=True,
            )
            return

        if skip_reason is not None:
            summary["skipped_count"] += 1
            summary["files"][index].update(
                status="skipped",
                reason_code=skip_reason,
                target_committed=False,
            )
            _persist_progress(
                task_id,
                summary,
                completed=index + 1,
                reporter=reporter,
                throttle_state=throttle_state,
                force=True,
            )
        else:
            summary["transferred_count"] += 1
            summary["files"][index].update(
                status="transferred",
                reason_code=None,
                target_committed=True,
            )
            _persist_progress(
                task_id,
                summary,
                completed=index + 1,
                reporter=reporter,
                throttle_state=throttle_state,
                force=False,
            )


def list_candidates(
    request: MediaStorageTransferCandidatesRequest,
) -> MediaStorageTransferCandidatesResponse:
    _, source_library = _validated_source(request.media_ids)
    _require_source_capability(_storage_for(source_library))
    targets = []
    for target_library in (
        MediaLibrary.select()
        .where(MediaLibrary.library_mode == "managed")
        .order_by(MediaLibrary.created_at.desc(), MediaLibrary.id.desc())
    ):
        if target_library.id == source_library.id:
            continue
        try:
            target_storage = _storage_for(target_library)
        except ApiError:
            continue
        if supports_media_transfer_target(target_storage):
            targets.append(
                MediaStorageTransferLibraryResource(
                    id=target_library.id,
                    name=target_library.name,
                )
            )
    return MediaStorageTransferCandidatesResponse(
        source_library=MediaStorageTransferLibraryResource(
            id=source_library.id,
            name=source_library.name,
        ),
        targets=targets,
    )


def enqueue(
    request: MediaStorageTransferRequest,
) -> MediaStorageTransferAcceptedResponse:
    medias, source, target = _validated_request(request)
    _require_capabilities(_storage_for(source), _storage_for(target))
    params = request.model_dump()
    params["_source_library_id"] = source.id
    files = [
        MediaStorageTransferFileResource(
            media_id=media.id,
            file_name=media.file_name,
            movie_number=media.movie_number,
            size_bytes=media.file_size_bytes,
        )
        for media in medias
    ]
    summary = MediaStorageTransferResult(
        unexecuted_media_ids=[media.id for media in medias],
        files=files,
    ).model_dump()
    # 建行与初始化 result_summary 必须在同一事务内，避免后台 TaskWorker 抢先领走空 summary。
    with get_database().atomic():
        task = task_runs.create_task_run(
            task_key=MEDIA_TRANSFER_TASK_KEY,
            task_name="媒体存储迁移",
            trigger_type="manual",
            scope_key=library_import_scope_key(library=target),
            params=params,
        )
        task.result_summary = summary
        task.save(only=[BackgroundTaskRun.result_summary])
    from src.service.system.task_queue_service import notify_lane_work

    notify_lane_work(MEDIA_TRANSFER_TASK_KEY)
    return MediaStorageTransferAcceptedResponse(
        task_run_id=task.id, task_key=task.task_key, state=task.state
    )


def list_files(task_run_id: int) -> list[MediaStorageTransferFileResource]:
    run = BackgroundTaskRun.get_or_none(BackgroundTaskRun.id == task_run_id)
    if run is None or run.task_key != MEDIA_TRANSFER_TASK_KEY:
        raise ApiError(404, "media_transfer_task_not_found", "迁移任务不存在")
    raw_files = (run.result_summary or {}).get("files", [])
    if not isinstance(raw_files, list):
        return []
    return [
        MediaStorageTransferFileResource.model_validate(item) for item in raw_files
    ]


def execute(reporter, params: dict[str, Any]) -> dict[str, Any]:
    request = MediaStorageTransferRequest.model_validate(params)
    task_id = reporter.task_run_id
    summary = dict(BackgroundTaskRun.get_by_id(task_id).result_summary or {})
    summary["files"] = [dict(item) for item in summary.get("files") or []]
    reporter.summary = summary
    try:
        with ExitStack() as batch:
            batch.enter_context(
                plugin_operation_lock(Path(settings.plugins.root_dir), shared=True)
            )
            source_id = params["_source_library_id"]
            for library_id in sorted({source_id, request.target_library_id}):
                batch.enter_context(media_operation_lock(LIBRARY_LOCK, library_id))
            source_library = MediaLibrary.get_by_id(source_id)
            if source_library.library_mode != "managed":
                raise ApiError(
                    422,
                    "media_transfer_source_external_scan_forbidden",
                    "外部扫描媒体库不支持跨库迁出",
                    {"library_id": source_library.id},
                )
            target_library = MediaLibrary.get_by_id(request.target_library_id)
            source_storage = _storage_for(source_library)
            target_storage = _storage_for(target_library)
            _require_capabilities(source_storage, target_storage)
            logger.info(
                "Media storage transfer started source_library_id={} target_library_id={} media_count={}",
                source_id,
                request.target_library_id,
                len(request.media_ids),
            )
            throttle_state: dict[str, Any] = {
                "last_saved_at": float("-inf"),
                "dirty_completed": None,
            }
            for index, media_id in enumerate(request.media_ids):
                _transfer_single_media(
                    task_id=task_id,
                    index=index,
                    media_id=media_id,
                    source_id=source_id,
                    source_storage=source_storage,
                    target_library=target_library,
                    target_storage=target_storage,
                    summary=summary,
                    reporter=reporter,
                    source_is_managed=source_library.library_mode == "managed",
                    throttle_state=throttle_state,
                )
            if throttle_state["dirty_completed"] is not None:
                _persist_progress(
                    task_id,
                    summary,
                    completed=throttle_state["dirty_completed"],
                    reporter=reporter,
                    throttle_state=throttle_state,
                    force=True,
                )
        if (
            summary.get("transferred_count", 0) == 0
            and summary.get("skipped_count", 0) == 0
            and (
                summary.get("failed_count", 0)
                or summary.get("cleanup_incomplete_count", 0)
            )
        ):
            raise _BatchFatalError(summary.get("reason_code") or "transfer_setup_failed")
        return summary
    except Exception as exc:
        if isinstance(exc, _BatchFatalError):
            reason = exc.reason
        else:
            reason = (
                "media_busy"
                if isinstance(exc, ApiError) and exc.status_code == 409
                else "transfer_setup_failed"
            )
            completed = sum(
                1
                for item in summary.get("files") or []
                if item.get("status") != "pending"
            )
            _mark_remaining_unexecuted(summary, completed)
            summary["reason_code"] = reason
            try:
                _save_progress(task_id, summary, completed=completed, reporter=reporter)
            except Exception:
                logger.warning("媒体迁移结果未确认 task_run_id={}", task_id)
        # 只记 reason，不落 provider 异常细节，避免凭据进入日志。
        logger.warning(
            "Media storage transfer failed task_run_id={} reason={}",
            task_id,
            reason,
        )
        raise RuntimeError("媒体迁移未全部完成，请查看任务结果") from None


def recover_interrupted_transfers() -> dict[str, int]:
    """对进程中断留下的失败迁移任务做终态收口：按媒体库归属区分是否已切换目标。"""
    count = 0
    runs = BackgroundTaskRun.select(
        BackgroundTaskRun.id,
        BackgroundTaskRun.params,
        BackgroundTaskRun.result_summary,
    ).where(
        (BackgroundTaskRun.task_key == MEDIA_TRANSFER_TASK_KEY)
        & (BackgroundTaskRun.state == "failed")
        & BackgroundTaskRun.result_summary.cast("TEXT").contains('"pending"')
    )
    for run in runs:
        summary = dict(run.result_summary or {})
        files = [dict(item) for item in summary.get("files") or []]
        first_pending = next(
            (idx for idx, item in enumerate(files) if item.get("status") == "pending"),
            None,
        )
        if first_pending is None:
            continue
        summary["files"] = files
        target_library_id = (run.params or {}).get("target_library_id")
        # 进度按时间节流，连续成功项中只有最后一条已切目标库的 pending 项可能未完成源清理。
        switched_indices: list[int] = []
        for idx in range(first_pending, len(files)):
            if files[idx].get("status") != "pending":
                break
            media = Media.get_or_none(Media.id == files[idx]["media_id"])
            if media is not None and media.library_id == target_library_id:
                switched_indices.append(idx)
            else:
                break
        if switched_indices:
            for idx in switched_indices[:-1]:
                summary["transferred_count"] = summary.get("transferred_count", 0) + 1
                files[idx].update(
                    status="transferred",
                    reason_code=None,
                    target_committed=True,
                )
            last_idx = switched_indices[-1]
            _record_issue(
                summary,
                last_idx,
                media_id=files[last_idx]["media_id"],
                reason_code="cleanup_unconfirmed",
                switched=True,
            )
            completed = last_idx + 1
        else:
            summary["reason_code"] = "interrupted"
            completed = first_pending
        _mark_remaining_unexecuted(summary, completed)
        _save_progress(run.id, summary, completed=completed)
        count += 1
    return {"interrupted_runs": count}
