"""媒体缩略图生成、重置与待处理状态统计。"""

from __future__ import annotations

import tempfile
import time
from dataclasses import dataclass
from datetime import timedelta
from inspect import signature
from pathlib import Path
from typing import Any

from loguru import logger
from peewee import fn

from src.common.media_paths import media_thumbnail_temp_root
from src.common.runtime_time import utc_now_for_db
from src.config.optional_services import image_search_enabled
from src.i18n import translate
from src.model import Image, Media, MediaLibrary, MediaThumbnail, get_database
from src.service.system.activity.task_execution import raise_if_task_cancelled
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderOperationError,
    ProviderUnavailableError,
    ThumbnailBackendUnavailable,
    ThumbnailGenerationDeferred,
)
from src.service.catalog import image_cleanup_service
from src.service.discovery import get_qdrant_thumbnail_store
from src.service.playback import media_thumbnail_storage
from src.service.playback.operation_locks import (
    MEDIA_LOCK,
    MediaOperationBusy,
    media_operation_lock,
)
from src.service.playback.provider_helpers import media_handle_for

MEDIA_THUMBNAIL_GENERATION_TASK_KEY = "media_thumbnail_generation"
PROGRESS_THROTTLE_SECONDS = 2.0
MAX_FAILURE_ATTEMPTS = 2
MAX_DEFERRED_ATTEMPTS = 3
DEFERRED_BACKOFF_BASE_SECONDS = 15 * 60
FAILURE_RETRY_BACKOFF_BASE_SECONDS = 15 * 60
FAILURE_RETRY_BACKOFF_MAX_SECONDS = 24 * 60 * 60
TERMINAL_ERROR_CODES = frozenset(
    {
        "thumbnail_generation_empty",
        "thumbnail_generation_insufficient_count",
        "thumbnail_generation_unparseable_filenames",
        "thumbnail_offset_invalid",
        "thumbnail_artifact_empty",
        "thumbnail_artifact_not_webp",
        "thumbnail_artifact_invalid",
    }
)


@dataclass(frozen=True)
class ThumbnailGenerationOutcome:
    state: str
    generated_count: int = 0
    error_code: str | None = None


@dataclass(frozen=True)
class ThumbnailMediaStateCounts:
    pending_media: int
    retry_wait_media: int
    terminal_failed_media: int


def _missing_thumbnail_condition():
    return ~fn.EXISTS(
        MediaThumbnail.select(MediaThumbnail.id).where(MediaThumbnail.media == Media.id)
    )


def _pending_or_due_condition(now):
    return Media.thumbnail_generation_state.in_(
        (Media.THUMBNAIL_STATE_PENDING, Media.THUMBNAIL_STATE_SUCCEEDED)
    ) | (
        (Media.thumbnail_generation_state == Media.THUMBNAIL_STATE_RETRY_WAIT)
        & (
            Media.thumbnail_next_retry_at.is_null(True)
            | (Media.thumbnail_next_retry_at <= now)
        )
    )


def has_pending_thumbnails() -> bool:
    """只读探测是否存在待生成或重试到期的媒体缩略图，供定时门控跳过空转。"""
    return (
        Media.select(Media.id)
        .where(
            Media.valid == True,
            Media.match_status == Media.MATCH_STATUS_MATCHED,
            _missing_thumbnail_condition(),
            _pending_or_due_condition(utc_now_for_db()),
        )
        .exists()
    )


def _candidate_entries() -> list[tuple[int, tuple[str, int]]]:
    rows = (
        Media.select(Media.id, MediaLibrary.provider_key, MediaLibrary.id)
        .join(MediaLibrary)
        .where(
            Media.valid == True,
            Media.match_status == Media.MATCH_STATUS_MATCHED,
            _missing_thumbnail_condition(),
            _pending_or_due_condition(utc_now_for_db()),
        )
        .order_by(Media.id)
        .tuples()
    )
    return [
        (media_id, (provider_key, library_id))
        for media_id, provider_key, library_id in rows
    ]


def count_media_states() -> ThumbnailMediaStateCounts:
    """一次 anti-join 统计三种缩略图待处理状态。"""
    pending_condition = (Media.valid == True) & _pending_or_due_condition(utc_now_for_db())
    row = (
        Media.select(
            fn.COUNT(Media.id).filter(pending_condition).alias("pending_media"),
            fn.COUNT(Media.id)
            .filter(Media.thumbnail_generation_state == Media.THUMBNAIL_STATE_RETRY_WAIT)
            .alias("retry_wait_media"),
            fn.COUNT(Media.id)
            .filter(Media.thumbnail_generation_state == Media.THUMBNAIL_STATE_TERMINAL)
            .alias("terminal_failed_media"),
        )
        .where(
            Media.match_status == Media.MATCH_STATUS_MATCHED,
            _missing_thumbnail_condition(),
        )
        .dicts()
        .get()
    )
    return ThumbnailMediaStateCounts(
        pending_media=int(row["pending_media"] or 0),
        retry_wait_media=int(row["retry_wait_media"] or 0),
        terminal_failed_media=int(row["terminal_failed_media"] or 0),
    )


def trigger_thumbnail_generation() -> None:
    """新媒体入库、匹配或重置缩略图后立即唤醒后台缩略图生成任务。"""
    from src.service.system import task_queue_service
    from src.service.system.language_service import task_language_scope

    try:
        if not has_pending_thumbnails():
            return
        with task_language_scope():
            task_queue_service.enqueue(
                task_key=MEDIA_THUMBNAIL_GENERATION_TASK_KEY,
                trigger_type="scheduled",
                conflict="skip",
            )
    except Exception:
        logger.warning(
            "Trigger thumbnail generation task failed task_key={}",
            MEDIA_THUMBNAIL_GENERATION_TASK_KEY,
            exc_info=True,
        )


def reset_media_thumbnails(media_ids: list[int], *, force: bool = False) -> int:
    """重置缩略图状态并在有受影响媒体时立即唤醒后台缩略图生成任务。"""
    reset_count = (
        force_reset_media_thumbnails(media_ids)
        if force
        else reset_terminal_media(media_ids)
    )
    if reset_count > 0:
        trigger_thumbnail_generation()
    return reset_count


def reset_terminal_media(media_ids: list[int]) -> int:
    return (
        Media.update(
            **Media.thumbnail_reset_values(
                Media.THUMBNAIL_STATE_PENDING,
                updated_at=utc_now_for_db(),
            )
        )
        .where(
            Media.id.in_(media_ids),
            Media.valid == True,
            Media.thumbnail_generation_state == Media.THUMBNAIL_STATE_TERMINAL,
            _missing_thumbnail_condition(),
        )
        .execute()
    )


def force_reset_media_thumbnails(media_ids: list[int]) -> int:
    """删除已有缩略图产物并把生成状态重置为 pending，待后台缩略图任务重建。

    时刻钉图与视频自选封面已拷贝为各自领域的用户资产，不在此处引用缩略图，
    删除后即可整体重建；媒体正在处理时抛 409（与删除媒体一致），重试幂等。
    """
    media_rows = list(
        Media.select(Media.id, Media.movie_number)
        .where(Media.id.in_(media_ids), Media.valid == True)
        .order_by(Media.id)
    )
    reset_count = 0
    for media in media_rows:
        with media_operation_lock(MEDIA_LOCK, media.id):
            thumbnail_image_ids = [
                image_id
                for (image_id,) in MediaThumbnail.select(MediaThumbnail.image_id)
                .where(MediaThumbnail.media == media.id)
                .tuples()
            ]
            with get_database().atomic():
                MediaThumbnail.delete().where(MediaThumbnail.media == media.id).execute()
                Media.update(
                    **Media.thumbnail_reset_values(
                        Media.THUMBNAIL_STATE_PENDING,
                        # 显式重置要求真实重生成，本次不被同 hash 收养劫持。
                        thumbnail_adoption_blocked=True,
                        updated_at=utc_now_for_db(),
                    )
                ).where(Media.id == media.id).execute()
                obsolete_image_paths: set[str] = set()
                if thumbnail_image_ids:
                    for image in Image.select().where(Image.id.in_(thumbnail_image_ids)):
                        obsolete_image_paths |= (
                            image_cleanup_service.delete_image_record_if_unused(image)
                        )

            image_cleanup_service.delete_obsolete_image_files(obsolete_image_paths)
            if media.movie_number and image_search_enabled():
                try:
                    get_qdrant_thumbnail_store().delete_by_media_id(media.id)
                except Exception as exc:
                    logger.warning(
                        "Delete media vectors failed media_id={} detail={}", media.id, exc
                    )
            reset_count += 1
    return reset_count


def minimum_acceptable_count(expected_count: int) -> int:
    return max(1, int(expected_count * 0.85))


def _generate_artifacts(media: Media, progress_callback=None) -> int:
    handle = media_handle_for(media)
    try:
        storage = MEDIA_PROVIDER_REGISTRY.storage_for(handle.library)
    except ProviderOperationError as exc:
        if exc.code != "unavailable" or not exc.retryable:
            raise
        raise ThumbnailGenerationDeferred(
            "媒体提供方暂不可用",
            error_code=exc.code,
            max_deferred_attempts=MAX_DEFERRED_ATTEMPTS,
            deferred_backoff_base_seconds=DEFERRED_BACKOFF_BASE_SECONDS,
        ) from exc
    temp_root = media_thumbnail_temp_root()
    temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=f"media-thumbnails-{media.id}-", dir=temp_root
    ) as workspace_name:
        workspace = Path(workspace_name)
        try:
            # 第三方或未更新提供方可能尚未声明 progress_callback 参数。
            progress_kwargs = (
                {"progress_callback": progress_callback}
                if "progress_callback" in signature(storage.generate_thumbnails).parameters
                else {}
            )
            generation = storage.generate_thumbnails(
                media=handle,
                workspace=workspace,
                **progress_kwargs,
            )
        except ProviderOperationError as exc:
            if exc.code != "unavailable" or not exc.retryable:
                raise
            raise ThumbnailGenerationDeferred(
                "媒体提供方暂不可用",
                error_code=exc.code,
                max_deferred_attempts=MAX_DEFERRED_ATTEMPTS,
                deferred_backoff_base_seconds=DEFERRED_BACKOFF_BASE_SECONDS,
            ) from exc

        if progress_callback:
            progress_callback(translate("tasks.media_thumbnail_generation.progress.validating"))
        expected_count = int(generation.expected_count)
        if expected_count < 0:
            raise RuntimeError("thumbnail_expected_count_invalid")

        valid_artifacts = []
        offsets: set[int] = set()
        for artifact in generation.artifacts:
            if artifact.offset_seconds in offsets:
                continue
            try:
                source = media_thumbnail_storage.validate_artifact(workspace, artifact)
            except ValueError as exc:
                logger.warning(
                    "Invalid thumbnail artifact media_id={} path={} detail={}",
                    media.id,
                    artifact.relative_path,
                    exc,
                )
                continue
            offsets.add(artifact.offset_seconds)
            valid_artifacts.append((artifact, source))

        minimum_count = minimum_acceptable_count(expected_count)
        if len(valid_artifacts) < minimum_count:
            raise RuntimeError(
                "thumbnail_generation_insufficient_count "
                f"expected={expected_count} minimum={minimum_count} "
                f"actual={len(valid_artifacts)}"
            )
        return media_thumbnail_storage.persist_thumbnails(media, valid_artifacts)


def _error_code(exc: Exception) -> str:
    error_code = getattr(exc, "error_code", None) or getattr(exc, "code", None)
    if isinstance(error_code, str) and error_code.strip():
        return error_code.strip()[:64]
    detail = str(exc).strip()
    if detail:
        return detail.split(maxsplit=1)[0].split(":", maxsplit=1)[0][:64]
    return type(exc).__name__.lower()[:64]


def _error_detail(exc: Exception) -> str:
    return (str(exc).strip() or type(exc).__name__)[:4000]


def _mark_succeeded(media: Media) -> None:
    Media.update(
        **Media.thumbnail_reset_values(
            Media.THUMBNAIL_STATE_SUCCEEDED,
            thumbnail_adoption_blocked=False,
            updated_at=utc_now_for_db(),
        )
    ).where(Media.id == media.id).execute()


def _mark_retry_or_terminal(
    media: Media,
    *,
    attempt_count: int,
    deferred_count: int,
    is_terminal: bool,
    backoff_seconds: int,
    error_code: str,
    error_detail: str,
) -> bool:
    now = utc_now_for_db()
    Media.update(
        thumbnail_generation_state=(
            Media.THUMBNAIL_STATE_TERMINAL if is_terminal else Media.THUMBNAIL_STATE_RETRY_WAIT
        ),
        thumbnail_attempt_count=attempt_count,
        thumbnail_deferred_count=deferred_count,
        thumbnail_next_retry_at=None if is_terminal else now + timedelta(seconds=backoff_seconds),
        thumbnail_last_error_code=error_code,
        thumbnail_last_error=error_detail,
        thumbnail_terminal_at=now if is_terminal else None,
        updated_at=now,
    ).where(Media.id == media.id).execute()
    return is_terminal


def _mark_deferred(
    media: Media,
    *,
    error_code: str,
    error_detail: str,
    max_attempts: int,
    backoff_base_seconds: int,
) -> bool:
    deferred_count = (media.thumbnail_deferred_count or 0) + 1
    backoff_seconds = min(
        max(1, backoff_base_seconds) * deferred_count,
        FAILURE_RETRY_BACKOFF_MAX_SECONDS,
    )
    return _mark_retry_or_terminal(
        media,
        attempt_count=media.thumbnail_attempt_count or 0,
        deferred_count=deferred_count,
        is_terminal=deferred_count > max(1, max_attempts),
        backoff_seconds=backoff_seconds,
        error_code=error_code,
        error_detail=error_detail,
    )


def _mark_failure(media: Media, exc: Exception) -> bool:
    attempt_count = (media.thumbnail_attempt_count or 0) + 1
    error_code = _error_code(exc)
    is_terminal = (
        not getattr(exc, "retryable", True)
        or error_code in TERMINAL_ERROR_CODES
        or attempt_count >= MAX_FAILURE_ATTEMPTS
    )
    backoff_seconds = min(
        FAILURE_RETRY_BACKOFF_BASE_SECONDS * attempt_count,
        FAILURE_RETRY_BACKOFF_MAX_SECONDS,
    )
    return _mark_retry_or_terminal(
        media,
        attempt_count=attempt_count,
        deferred_count=media.thumbnail_deferred_count or 0,
        is_terminal=is_terminal,
        backoff_seconds=backoff_seconds,
        error_code=error_code,
        error_detail=_error_detail(exc),
    )


def _generate_one_locked(media_id: int, progress_callback=None) -> ThumbnailGenerationOutcome:
    media = Media.get_or_none(Media.id == media_id)
    if media is None or not media.valid:
        return ThumbnailGenerationOutcome("skipped")
    if MediaThumbnail.select().where(MediaThumbnail.media == media).exists():
        _mark_succeeded(media)
        return ThumbnailGenerationOutcome("skipped")
    try:
        adopted_count = media_thumbnail_storage.adopt_for_media(media)
    except Exception:
        # 收养只是省一次远端生成，失败不能挡住真实生成。
        adopted_count = 0
        logger.exception("Media thumbnail adoption failed media_id={}", media_id)
    if adopted_count:
        return ThumbnailGenerationOutcome("adopted", generated_count=adopted_count)
    try:
        generated_count = _generate_artifacts(media, progress_callback)
    except ThumbnailBackendUnavailable as exc:
        logger.warning(
            "Media thumbnail backend unavailable media_id={} code={} detail={}",
            media_id,
            exc.error_code,
            exc,
        )
        return ThumbnailGenerationOutcome("backend_unavailable", error_code=exc.error_code)
    except ProviderUnavailableError:
        terminal = _mark_deferred(
            media,
            error_code="provider_not_installed",
            error_detail="媒体提供方暂不可用",
            max_attempts=MAX_DEFERRED_ATTEMPTS,
            backoff_base_seconds=DEFERRED_BACKOFF_BASE_SECONDS,
        )
        return ThumbnailGenerationOutcome(
            "terminal_failed" if terminal else "deferred",
            error_code="provider_not_installed",
        )
    except ThumbnailGenerationDeferred as exc:
        error_code = _error_code(exc)
        terminal = _mark_deferred(
            media,
            error_code=error_code,
            error_detail=_error_detail(exc),
            max_attempts=exc.max_deferred_attempts,
            backoff_base_seconds=exc.deferred_backoff_base_seconds,
        )
        return ThumbnailGenerationOutcome(
            "terminal_failed" if terminal else "deferred",
            error_code=error_code,
        )
    except Exception as exc:
        # 缩略图已落库但清理临时目录/备份等后置步骤异常时，按成功收口，
        # 避免媒体既有缩略图又永久滞留失败态（候选查询会排除已有缩略图的媒体）。
        persisted_count = (
            MediaThumbnail.select(MediaThumbnail.id)
            .where(MediaThumbnail.media == media)
            .count()
        )
        if persisted_count > 0:
            logger.warning(
                "Media thumbnail post-commit cleanup failed after persistence media_id={} detail={}",
                media_id,
                exc,
            )
            _mark_succeeded(media)
            return ThumbnailGenerationOutcome(
                "succeeded", generated_count=persisted_count
            )
        terminal = _mark_failure(media, exc)
        error_code = _error_code(exc)
        logger.warning(
            "Media thumbnail generation failed media_id={} code={} terminal={} detail={}",
            media_id,
            error_code,
            terminal,
            exc,
        )
        return ThumbnailGenerationOutcome(
            "terminal_failed" if terminal else "retryable_failed",
            error_code=error_code,
        )
    _mark_succeeded(media)
    return ThumbnailGenerationOutcome("succeeded", generated_count=generated_count)


def _generate_one(media_id: int, progress_callback=None) -> ThumbnailGenerationOutcome:
    try:
        with media_operation_lock(MEDIA_LOCK, media_id):
            return _generate_one_locked(media_id, progress_callback)
    except MediaOperationBusy:
        return ThumbnailGenerationOutcome("skipped")


def generate_pending_thumbnails(*, reporter) -> dict[str, Any]:
    started_at = time.time()
    last_emit_at = 0.0
    reporter.emit(
        current=0,
        total=0,
        text=translate("tasks.media_thumbnail_generation.progress.scan_querying"),
    )
    entries = _candidate_entries()
    reporter.emit(
        current=len(entries),
        total=len(entries),
        text=translate(
            "tasks.media_thumbnail_generation.progress.scan_completed",
            pending=len(entries),
        ),
    )
    logger.info("Media thumbnail generation started pending_media={}", len(entries))
    step = max(len(entries) // 20, 1)
    stats: dict[str, Any] = {
        "pending_media": len(entries),
        "successful_media": 0,
        "generated_thumbnails": 0,
        "adopted_media": 0,
        "adopted_thumbnails": 0,
        "deferred_media": 0,
        "retryable_failed_media": 0,
        "terminal_failed_media": 0,
        "failed_media_ids": [],
        "terminal_failed_media_ids": [],
        "backend_failed_lanes": 0,
        "backend_deferred_media": 0,
        "backend_failure_codes": [],
        "skipped_media": 0,
    }
    paused_lanes: set[tuple[str, int]] = set()

    def emit_progress(completed: int, action: str, *, force: bool = True) -> None:
        nonlocal last_emit_at
        now = time.monotonic()
        if not force and now - last_emit_at < PROGRESS_THROTTLE_SECONDS:
            return
        reporter.emit(
            current=completed,
            total=len(entries),
            text=translate(
                "tasks.media_thumbnail_generation.progress.generating",
                action=action,
                current=completed,
                total=len(entries),
                successful=stats["successful_media"],
                adopted=stats["adopted_media"],
                deferred=stats["deferred_media"] + stats["backend_deferred_media"],
                failed=stats["retryable_failed_media"] + stats["terminal_failed_media"],
                skipped=stats["skipped_media"],
            ),
            summary_patch=stats,
        )
        last_emit_at = now

    emit_progress(
        0,
        translate(
            "tasks.media_thumbnail_generation.progress.action.start"
            if entries
            else "tasks.media_thumbnail_generation.progress.action.no_pending"
        ),
    )
    for completed, (media_id, lane) in enumerate(entries, start=1):
        raise_if_task_cancelled(reporter)
        if completed == 1 or completed % step == 0:
            logger.info(
                "Media thumbnail generation progress completed={}/{} successful={} deferred={} failed={}",
                completed,
                len(entries),
                stats["successful_media"],
                stats["deferred_media"] + stats["backend_deferred_media"],
                stats["retryable_failed_media"] + stats["terminal_failed_media"],
            )
        if lane in paused_lanes:
            stats["backend_deferred_media"] += 1
            emit_progress(
                completed,
                translate(
                    "tasks.media_thumbnail_generation.progress.action.lane_unavailable",
                    media_id=media_id,
                ),
            )
            continue
        emit_progress(
            completed - 1,
            translate(
                "tasks.media_thumbnail_generation.progress.action.preparing",
                media_id=media_id,
            ),
        )
        outcome = _generate_one(
            media_id,
            progress_callback=lambda action, completed=completed, media_id=media_id: emit_progress(
                completed - 1,
                translate(
                    "tasks.media_thumbnail_generation.progress.action.media_step",
                    media_id=media_id,
                    action=action,
                ),
                force=False,
            ),
        )
        if outcome.state == "backend_unavailable":
            paused_lanes.add(lane)
            stats["backend_failed_lanes"] += 1
            stats["backend_deferred_media"] += 1
            if outcome.error_code:
                stats["backend_failure_codes"].append(outcome.error_code)
        elif outcome.state == "succeeded":
            stats["successful_media"] += 1
            stats["generated_thumbnails"] += outcome.generated_count
        elif outcome.state == "adopted":
            stats["adopted_media"] += 1
            stats["adopted_thumbnails"] += outcome.generated_count
        elif outcome.state == "deferred":
            stats["deferred_media"] += 1
        elif outcome.state == "retryable_failed":
            stats["retryable_failed_media"] += 1
            stats["failed_media_ids"].append(media_id)
        elif outcome.state == "terminal_failed":
            stats["terminal_failed_media"] += 1
            stats["failed_media_ids"].append(media_id)
            stats["terminal_failed_media_ids"].append(media_id)
        else:
            stats["skipped_media"] += 1
        emit_progress(
            completed,
            translate(
                "tasks.media_thumbnail_generation.progress.action.media_finished",
                media_id=media_id,
            ),
        )
    if entries:
        emit_progress(
            len(entries),
            translate("tasks.media_thumbnail_generation.progress.action.finished"),
        )
    logger.info(
        "Finished media thumbnail generation pending_media={} successful_media={} "
        "generated_thumbnails={} terminal_failed_media={} elapsed_ms={}",
        stats["pending_media"],
        stats["successful_media"],
        stats["generated_thumbnails"],
        stats["terminal_failed_media"],
        int((time.time() - started_at) * 1000),
    )
    return stats


__all__ = [
    "DEFERRED_BACKOFF_BASE_SECONDS",
    "FAILURE_RETRY_BACKOFF_BASE_SECONDS",
    "FAILURE_RETRY_BACKOFF_MAX_SECONDS",
    "MAX_DEFERRED_ATTEMPTS",
    "MAX_FAILURE_ATTEMPTS",
    "MEDIA_THUMBNAIL_GENERATION_TASK_KEY",
    "PROGRESS_THROTTLE_SECONDS",
    "TERMINAL_ERROR_CODES",
    "ThumbnailGenerationOutcome",
    "ThumbnailMediaStateCounts",
    "count_media_states",
    "force_reset_media_thumbnails",
    "generate_pending_thumbnails",
    "has_pending_thumbnails",
    "minimum_acceptable_count",
    "reset_media_thumbnails",
    "reset_terminal_media",
    "trigger_thumbnail_generation",
]
