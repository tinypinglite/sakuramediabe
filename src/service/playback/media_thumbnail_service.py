"""媒体缩略图生成、心跳进度、重置与列表查询。"""

from __future__ import annotations

import tempfile
import time
from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta
from inspect import signature
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any

from loguru import logger
from peewee import fn

from src.common.runtime_time import utc_now_for_db
from src.config.optional_services import image_search_enabled
from src.i18n import current_language, translate
from src.model import Image, Media, MediaLibrary, MediaThumbnail, get_database
from src.model.base import ensure_database_ready
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderOperationError,
    ProviderUnavailableError,
    ThumbnailBackendUnavailable,
    ThumbnailGenerationDeferred,
)
from src.service.catalog.image_cleanup_service import ImageCleanupService
from src.service.discovery import get_qdrant_thumbnail_store
from src.service.playback.media_thumbnail_storage import (
    ThumbnailAdoptionService,
    ThumbnailArtifactService,
)
from src.service.playback.operation_locks import (
    MEDIA_LOCK,
    MediaOperationBusy,
    media_operation_lock,
)
from src.service.playback.provider_helpers import media_handle_for


class ThumbnailTaskProgress:
    """Keep thumbnail work visible while provider calls block."""

    INTERVAL_SECONDS = 2

    def __init__(self, reporter):
        self.reporter = reporter
        # 心跳线程不继承任务线程的语言上下文，这里固定用任务开始时的语言。
        self.locale = current_language()
        self.payload = None
        self.changed_at = time.monotonic()
        self.last_emit_at = 0.0
        self.lock = Lock()
        self.stop = Event()
        self.thread = Thread(target=self._heartbeat, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.stop.set()
        self.thread.join()

    def emit(self, *, force=True, **payload):
        with self.lock:
            if self.payload != payload:
                self.changed_at = time.monotonic()
            self.payload = deepcopy(payload)
            if force or time.monotonic() - self.last_emit_at >= self.INTERVAL_SECONDS:
                self._emit()

    def _emit(self):
        payload = dict(self.payload)
        elapsed = int(time.monotonic() - self.changed_at)
        if elapsed >= self.INTERVAL_SECONDS:
            payload["text"] += " · " + translate(
                "tasks.media_thumbnail_generation.progress.waiting",
                locale=self.locale,
                seconds=elapsed,
                default=f"本步骤已等待 {elapsed} 秒",
            )
        self.reporter.emit(**payload)
        self.last_emit_at = time.monotonic()

    def _heartbeat(self):
        while not self.stop.wait(self.INTERVAL_SECONDS):
            try:
                with self.lock:
                    if (
                        self.payload
                        and time.monotonic() - self.last_emit_at >= self.INTERVAL_SECONDS
                    ):
                        with get_database().connection_context():
                            self._emit()
            except Exception:
                logger.exception("Thumbnail task progress heartbeat failed")


class ThumbnailDeferred(RuntimeError):
    """媒体源暂未就绪；必须带有限次退避策略，不能无限 pending。"""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "thumbnail_source_deferred",
        max_deferred_attempts: int,
        deferred_backoff_base_seconds: int,
    ) -> None:
        if max_deferred_attempts <= 0:
            raise ValueError("max_deferred_attempts_must_be_positive")
        if deferred_backoff_base_seconds <= 0:
            raise ValueError("deferred_backoff_base_seconds_must_be_positive")
        super().__init__(message)
        self.error_code = error_code
        self.max_deferred_attempts = max_deferred_attempts
        self.deferred_backoff_base_seconds = deferred_backoff_base_seconds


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


class MediaThumbnailService:
    """Generate, reset and inspect media thumbnail sets through their provider."""

    TASK_KEY = "media_thumbnail_generation"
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

    @staticmethod
    def _thumbnail_exists_query():
        return MediaThumbnail.select(MediaThumbnail.id).where(MediaThumbnail.media == Media.id)

    @classmethod
    def _missing_thumbnail_condition(cls):
        return ~fn.EXISTS(cls._thumbnail_exists_query())

    @classmethod
    def _pending_or_due_condition(cls, now):
        return Media.thumbnail_generation_state.in_(
            (Media.THUMBNAIL_STATE_PENDING, Media.THUMBNAIL_STATE_SUCCEEDED)
        ) | (
            (Media.thumbnail_generation_state == Media.THUMBNAIL_STATE_RETRY_WAIT)
            & (
                Media.thumbnail_next_retry_at.is_null(True)
                | (Media.thumbnail_next_retry_at <= now)
            )
        )

    @classmethod
    def _candidate_query(cls):
        return (
            Media.select(Media.id)
            .join(MediaLibrary)
            .where(
                Media.valid == True,
                cls._missing_thumbnail_condition(),
                cls._pending_or_due_condition(utc_now_for_db()),
            )
            .order_by(Media.id)
        )

    @classmethod
    def _candidate_entries(cls) -> list[tuple[int, tuple[str, int]]]:
        return [
            (int(media_id), (str(provider_key), int(library_id)))
            for media_id, provider_key, library_id in (
                cls._candidate_query()
                .select(Media.id, MediaLibrary.provider_key, MediaLibrary.id)
                .tuples()
            )
        ]

    @classmethod
    def count_media_states(cls) -> ThumbnailMediaStateCounts:
        """一次 anti-join 统计三种缩略图待处理状态。"""
        pending_condition = (Media.valid == True) & cls._pending_or_due_condition(
            utc_now_for_db()
        )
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
            .where(cls._missing_thumbnail_condition())
            .dicts()
            .get()
        )
        return ThumbnailMediaStateCounts(
            pending_media=int(row["pending_media"] or 0),
            retry_wait_media=int(row["retry_wait_media"] or 0),
            terminal_failed_media=int(row["terminal_failed_media"] or 0),
        )

    @classmethod
    def count_pending_media(cls) -> int:
        return cls.count_media_states().pending_media

    @classmethod
    def count_retry_wait_media(cls) -> int:
        return cls.count_media_states().retry_wait_media

    @classmethod
    def count_terminal_failed_media(cls) -> int:
        return cls.count_media_states().terminal_failed_media

    @classmethod
    def reset_terminal_media(cls, media_ids: list[int]) -> int:
        ensure_database_ready()
        return Media.update(
            **Media.thumbnail_reset_values(
                Media.THUMBNAIL_STATE_PENDING,
                updated_at=utc_now_for_db(),
            )
        ).where(
            Media.id.in_(media_ids),
            Media.valid == True,
            Media.thumbnail_generation_state == Media.THUMBNAIL_STATE_TERMINAL,
            cls._missing_thumbnail_condition(),
        ).execute()

    @classmethod
    def force_reset_media_thumbnails(cls, media_ids: list[int]) -> int:
        """删除已有缩略图产物并把生成状态重置为 pending，重生成交给定时任务。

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
                    MediaThumbnail.delete().where(
                        MediaThumbnail.media == media.id
                    ).execute()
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
                                ImageCleanupService.delete_image_record_if_unused(image)
                            )

                ImageCleanupService.delete_obsolete_image_files(obsolete_image_paths)
                if media.movie_number and image_search_enabled():
                    try:
                        get_qdrant_thumbnail_store().delete_by_media_id(media.id)
                    except Exception as exc:
                        logger.warning(
                            "Delete media vectors failed media_id={} detail={}",
                            media.id,
                            exc,
                        )
                reset_count += 1
        return reset_count

    @classmethod
    def list_media_thumbnails(cls, media_id: int):
        return ThumbnailArtifactService.list_media_thumbnails(media_id)

    @staticmethod
    def minimum_acceptable_count(expected_count: int) -> int:
        return max(1, int(expected_count * 0.85))

    @classmethod
    def _generate_artifacts(cls, media: Media, progress_callback=None) -> int:
        handle = media_handle_for(media)
        with tempfile.TemporaryDirectory(prefix=f"media-thumbnails-{media.id}-") as workspace_name:
            workspace = Path(workspace_name)
            try:
                storage = MEDIA_PROVIDER_REGISTRY.storage_for(handle.library)
                # 已安装的旧提供方尚未接收缩略图进度回调。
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
            except ThumbnailGenerationDeferred as exc:
                raise ThumbnailDeferred(
                    str(exc),
                    error_code=exc.error_code,
                    max_deferred_attempts=exc.max_deferred_attempts,
                    deferred_backoff_base_seconds=exc.deferred_backoff_base_seconds,
                ) from exc
            except ProviderOperationError as exc:
                if exc.code != "unavailable" or not exc.retryable:
                    raise
                raise ThumbnailDeferred(
                    "媒体提供方暂不可用",
                    error_code=exc.code,
                    max_deferred_attempts=cls.MAX_DEFERRED_ATTEMPTS,
                    deferred_backoff_base_seconds=cls.DEFERRED_BACKOFF_BASE_SECONDS,
                ) from exc
            if progress_callback:
                progress_callback(
                    translate("tasks.media_thumbnail_generation.progress.validating")
                )
            expected_count = int(generation.expected_count)
            if expected_count < 0:
                raise RuntimeError("thumbnail_expected_count_invalid")
            valid_artifacts = []
            offsets: set[int] = set()
            for artifact in generation.artifacts:
                if artifact.offset_seconds in offsets:
                    continue
                try:
                    source = ThumbnailArtifactService.validate_artifact(workspace, artifact)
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
            minimum_count = cls.minimum_acceptable_count(expected_count)
            if len(valid_artifacts) < minimum_count:
                raise RuntimeError(
                    "thumbnail_generation_insufficient_count "
                    f"expected={expected_count} minimum={minimum_count} "
                    f"actual={len(valid_artifacts)}"
                )
            return ThumbnailArtifactService.persist(media, valid_artifacts)

    @staticmethod
    def _error_code(exc: Exception) -> str:
        error_code = getattr(exc, "error_code", None) or getattr(exc, "code", None)
        if isinstance(error_code, str) and error_code.strip():
            return error_code.strip()[:64]
        detail = str(exc).strip()
        if detail:
            return detail.split(maxsplit=1)[0].split(":", maxsplit=1)[0][:64]
        return type(exc).__name__.lower()[:64]

    @staticmethod
    def _error_detail(exc: Exception) -> str:
        return (str(exc).strip() or type(exc).__name__)[:4000]

    @classmethod
    def _write_state(
        cls,
        media: Media,
        *,
        state: str,
        attempt_count: int,
        deferred_count: int,
        next_retry_at,
        error_code: str | None,
        error_detail: str | None,
        terminal_at,
        clear_adoption_block: bool = False,
    ) -> None:
        updates = {
            "thumbnail_generation_state": state,
            "thumbnail_attempt_count": attempt_count,
            "thumbnail_deferred_count": deferred_count,
            "thumbnail_next_retry_at": next_retry_at,
            "thumbnail_last_error_code": error_code,
            "thumbnail_last_error": error_detail,
            "thumbnail_terminal_at": terminal_at,
            "updated_at": utc_now_for_db(),
        }
        if clear_adoption_block:
            updates["thumbnail_adoption_blocked"] = False
        Media.update(**updates).where(Media.id == media.id).execute()

    @classmethod
    def _mark_succeeded(cls, media: Media) -> None:
        cls._write_state(
            media,
            state=Media.THUMBNAIL_STATE_SUCCEEDED,
            attempt_count=0,
            deferred_count=0,
            next_retry_at=None,
            error_code=None,
            error_detail=None,
            terminal_at=None,
            clear_adoption_block=True,
        )

    @classmethod
    def _mark_deferred(cls, media: Media, exc: ThumbnailDeferred) -> bool:
        now = utc_now_for_db()
        attempt_count = int(media.thumbnail_attempt_count or 0)
        deferred_count = int(media.thumbnail_deferred_count or 0) + 1
        if deferred_count > exc.max_deferred_attempts:
            cls._write_state(
                media,
                state=Media.THUMBNAIL_STATE_TERMINAL,
                attempt_count=attempt_count,
                deferred_count=deferred_count,
                next_retry_at=None,
                error_code=cls._error_code(exc),
                error_detail=cls._error_detail(exc),
                terminal_at=now,
            )
            return True
        backoff_seconds = min(
            exc.deferred_backoff_base_seconds * deferred_count,
            cls.FAILURE_RETRY_BACKOFF_MAX_SECONDS,
        )
        cls._write_state(
            media,
            state=Media.THUMBNAIL_STATE_RETRY_WAIT,
            attempt_count=attempt_count,
            deferred_count=deferred_count,
            next_retry_at=now + timedelta(seconds=backoff_seconds),
            error_code=cls._error_code(exc),
            error_detail=cls._error_detail(exc),
            terminal_at=None,
        )
        return False

    @classmethod
    def _mark_failure(cls, media: Media, exc: Exception) -> bool:
        now = utc_now_for_db()
        attempt_count = int(media.thumbnail_attempt_count or 0) + 1
        error_code = cls._error_code(exc)
        retryable = getattr(exc, "retryable", True)
        is_terminal = (
            not retryable
            or error_code in cls.TERMINAL_ERROR_CODES
            or attempt_count >= cls.MAX_FAILURE_ATTEMPTS
        )
        if is_terminal:
            cls._write_state(
                media,
                state=Media.THUMBNAIL_STATE_TERMINAL,
                attempt_count=attempt_count,
                deferred_count=int(media.thumbnail_deferred_count or 0),
                next_retry_at=None,
                error_code=error_code,
                error_detail=cls._error_detail(exc),
                terminal_at=now,
            )
            return True
        backoff_seconds = min(
            cls.FAILURE_RETRY_BACKOFF_BASE_SECONDS * attempt_count,
            cls.FAILURE_RETRY_BACKOFF_MAX_SECONDS,
        )
        cls._write_state(
            media,
            state=Media.THUMBNAIL_STATE_RETRY_WAIT,
            attempt_count=attempt_count,
            deferred_count=int(media.thumbnail_deferred_count or 0),
            next_retry_at=now + timedelta(seconds=backoff_seconds),
            error_code=error_code,
            error_detail=cls._error_detail(exc),
            terminal_at=None,
        )
        return False

    @classmethod
    def _generate_one(cls, media_id: int, progress_callback=None) -> ThumbnailGenerationOutcome:
        ensure_database_ready()
        try:
            with media_operation_lock(MEDIA_LOCK, media_id):
                return cls._generate_one_locked(media_id, progress_callback)
        except MediaOperationBusy:
            return ThumbnailGenerationOutcome("skipped")

    @classmethod
    def _generate_one_locked(
        cls, media_id: int, progress_callback=None
    ) -> ThumbnailGenerationOutcome:
        media = Media.get_or_none(Media.id == media_id)
        if media is None or not media.valid:
            return ThumbnailGenerationOutcome("skipped")
        if MediaThumbnail.select().where(MediaThumbnail.media == media).exists():
            cls._mark_succeeded(media)
            return ThumbnailGenerationOutcome("skipped")
        try:
            adopted_count = ThumbnailAdoptionService.adopt_for_media(media)
        except Exception:
            # 收养只是省一次远端生成，失败不能挡住真实生成。
            adopted_count = 0
            logger.exception("Media thumbnail adoption failed media_id={}", media_id)
        if adopted_count:
            return ThumbnailGenerationOutcome("adopted", generated_count=adopted_count)
        try:
            generated_count = cls._generate_artifacts(media, progress_callback)
        except ThumbnailBackendUnavailable as exc:
            logger.warning(
                "Media thumbnail backend unavailable media_id={} code={} detail={}",
                media_id,
                exc.error_code,
                exc,
            )
            return ThumbnailGenerationOutcome("backend_unavailable", error_code=exc.error_code)
        except ProviderUnavailableError:
            deferred = ThumbnailDeferred(
                "媒体提供方暂不可用",
                error_code="provider_not_installed",
                max_deferred_attempts=cls.MAX_DEFERRED_ATTEMPTS,
                deferred_backoff_base_seconds=cls.DEFERRED_BACKOFF_BASE_SECONDS,
            )
            terminal = cls._mark_deferred(media, deferred)
            return ThumbnailGenerationOutcome(
                "terminal_failed" if terminal else "deferred",
                error_code=deferred.error_code,
            )
        except ThumbnailDeferred as exc:
            terminal = cls._mark_deferred(media, exc)
            return ThumbnailGenerationOutcome(
                "terminal_failed" if terminal else "deferred",
                error_code=cls._error_code(exc),
            )
        except Exception as exc:
            if MediaThumbnail.select().where(MediaThumbnail.media == media).exists():
                cls._mark_succeeded(media)
                return ThumbnailGenerationOutcome("succeeded")
            terminal = cls._mark_failure(media, exc)
            logger.warning(
                "Media thumbnail generation failed media_id={} code={} terminal={} detail={}",
                media_id,
                cls._error_code(exc),
                terminal,
                exc,
            )
            return ThumbnailGenerationOutcome(
                "terminal_failed" if terminal else "retryable_failed",
                error_code=cls._error_code(exc),
            )
        cls._mark_succeeded(media)
        return ThumbnailGenerationOutcome("succeeded", generated_count=generated_count)

    @classmethod
    def generate_pending_thumbnails(cls, *, reporter) -> dict[str, Any]:
        with ThumbnailTaskProgress(reporter) as progress:
            return cls._generate_pending_thumbnails(progress)

    @classmethod
    def _generate_pending_thumbnails(cls, reporter) -> dict[str, Any]:
        started_at = time.time()
        reporter.emit(
            current=0,
            total=0,
            text=translate("tasks.media_thumbnail_generation.progress.scan_querying"),
        )
        entries = cls._candidate_entries()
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

        def emit_progress(completed: int, action: str, *, force=True) -> None:
            reporter.emit(
                force=force,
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

        emit_progress(
            0,
            translate(
                "tasks.media_thumbnail_generation.progress.action.start"
                if entries
                else "tasks.media_thumbnail_generation.progress.action.no_pending"
            ),
        )
        for completed, (media_id, lane) in enumerate(entries, start=1):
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
            outcome = cls._generate_one(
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


MediaThumbnailTaskService = MediaThumbnailService

__all__ = [
    "MediaThumbnailService",
    "MediaThumbnailTaskService",
    "ThumbnailDeferred",
    "ThumbnailGenerationOutcome",
    "ThumbnailMediaStateCounts",
    "ThumbnailTaskProgress",
]
