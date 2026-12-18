"""媒体巡检与批量回填维护任务（文件哈希、技术信息、缩略图打包、有效性巡检）。"""

from __future__ import annotations

import functools
import operator
import os
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

from loguru import logger
from peewee import fn

from src.common.image_store import write_pack
from src.common.media_formats import normalize_media_resolution
from src.common.media_paths import image_pack_relative_path, media_image_root_path
from src.common.runtime_time import utc_now_for_db
from src.i18n import translate
from src.model import Image, Media, MediaLibrary, MediaThumbnail
from src.service.system.activity.task_execution import raise_if_task_cancelled
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ContentHashKind,
    MediaContentHashes,
    ProviderOperationError,
    ProviderUnavailableError,
    supported_content_hashes_for,
)
from src.service.playback.operation_locks import (
    LIBRARY_LOCK,
    MEDIA_LOCK,
    MediaOperationBusy,
    media_operation_lock,
)
from src.service.playback.provider_helpers import (
    library_handle_for,
    media_handle_for,
    normalize_content_hashes,
)

MEDIA_FILE_HASH_BACKFILL_TASK_KEY = "media_file_hash_backfill"
MEDIA_CONTENT_HASH_BACKFILL_TASK_KEY = "media_content_hash_backfill"
MEDIA_VIDEO_INFO_BACKFILL_TASK_KEY = "media_video_info_backfill"
MEDIA_THUMBNAIL_PACK_BACKFILL_TASK_KEY = "media_thumbnail_pack_backfill"
MEDIA_FILE_SCAN_TASK_KEY = "media_file_scan"

_CONTENT_HASH_FIELDS: dict[ContentHashKind, tuple[str, Any]] = {
    "md5": ("content_md5", Media.content_md5),
    "sha1": ("content_sha1", Media.content_sha1),
    "gcid": ("content_gcid", Media.content_gcid),
}


def _cached_storage(storage_by_library: dict[int, Any], library_handle) -> Any:
    storage = storage_by_library.get(library_handle.library_id)
    if storage is None:
        storage = MEDIA_PROVIDER_REGISTRY.storage_for(library_handle)
        storage_by_library[library_handle.library_id] = storage
    return storage


def _should_log_progress(completed: int, total: int) -> bool:
    step = max(total // 20, 1)
    return completed == 1 or completed % step == 0


def _run_locked_media_batch(
    media_ids: list[int],
    *,
    task_label: str,
    stats: dict[str, Any],
    busy_key: str,
    process: Callable[[int], None],
    emit_progress: Callable[[int], None],
    emit_initial: bool = False,
    reporter: Any = None,
) -> dict[str, Any]:
    """按 media_id 串行持 MEDIA_LOCK 批跑，统一处理锁忙、异常统计与进度日志。"""
    total = len(media_ids)
    logger.info("{} started total={}", task_label, total)
    if emit_initial:
        emit_progress(0)
    for completed, media_id in enumerate(media_ids, start=1):
        raise_if_task_cancelled(reporter)
        try:
            with media_operation_lock(MEDIA_LOCK, media_id):
                process(media_id)
        except MediaOperationBusy:
            stats[busy_key] += 1
        except Exception as exc:
            stats["failed_media"] += 1
            logger.warning("{} failed media_id={} detail={}", task_label, media_id, exc)
        emit_progress(completed)
        if _should_log_progress(completed, total):
            logger.info("{} progress completed={}/{} stats={}", task_label, completed, total, stats)
    return stats


# ---------------------------------------------------------------------------
# 1. 空文件哈希补算
# ---------------------------------------------------------------------------


def _missing_file_hash_condition():
    return Media.file_hash.is_null(True) | (Media.file_hash == "")


def backfill_missing_file_hashes(*, reporter) -> dict[str, Any]:
    media_ids = [
        media_id
        for (media_id,) in (
            Media.select(Media.id)
            .where(_missing_file_hash_condition())
            .order_by(Media.id)
            .tuples()
        )
    ]
    stats: dict[str, Any] = {
        "missing_media": len(media_ids),
        "updated_media": 0,
        "failed_media": 0,
        "skipped_media": 0,
    }
    storage_by_library: dict[int, Any] = {}

    def process(media_id: int) -> None:
        media = (
            Media.select(Media, MediaLibrary)
            .join(MediaLibrary)
            .where(Media.id == media_id, _missing_file_hash_condition())
            .get_or_none()
        )
        if media is None:
            stats["skipped_media"] += 1
            return
        handle = media_handle_for(media)
        file_hash = _cached_storage(storage_by_library, handle.library).compute_file_hash(media=handle)
        if not isinstance(file_hash, str) or not file_hash:
            raise ValueError("provider returned an invalid media file hash")
        media.file_hash = file_hash
        media.save(only=[Media.file_hash])
        stats["updated_media"] += 1

    def emit_progress(completed: int) -> None:
        reporter.emit(
            current=completed,
            total=len(media_ids),
            text=translate(
                "tasks.media_file_hash_backfill.progress.completed",
                current=completed,
                total=len(media_ids),
                updated=stats["updated_media"],
                skipped=stats["skipped_media"],
                failed=stats["failed_media"],
            ),
            summary_patch=stats,
        )

    return _run_locked_media_batch(
        media_ids,
        task_label="Media file hash backfill",
        stats=stats,
        busy_key="skipped_media",
        process=process,
        emit_progress=emit_progress,
        reporter=reporter,
    )


# ---------------------------------------------------------------------------
# 1.5 原生内容哈希补齐
# ---------------------------------------------------------------------------


def _missing_content_hash_condition(supported_kinds: frozenset[ContentHashKind]):
    return functools.reduce(
        operator.or_,
        (
            field.is_null(True) | (fn.TRIM(field) == "")
            for kind in sorted(supported_kinds)
            for _attr, field in (_CONTENT_HASH_FIELDS[kind],)
        ),
    )


def has_missing_content_hashes() -> bool:
    """只读检查是否存在支持原生哈希且仍有缺失列的在线媒体，供定时调度门控跳过空转。"""
    for library in MediaLibrary.select().order_by(MediaLibrary.id):
        if not (
            Media.select(Media.id)
            .where(Media.library == library.id, Media.valid == True)
            .exists()
        ):
            continue
        try:
            storage = MEDIA_PROVIDER_REGISTRY.storage_for(library_handle_for(library))
        except Exception as exc:
            logger.debug(
                "Media content hash probe skipped library_id={} provider_key={} detail={}",
                library.id,
                library.provider_key,
                exc,
            )
            continue
        supported_kinds = supported_content_hashes_for(storage)
        if not supported_kinds:
            continue
        if (
            Media.select(Media.id)
            .where(
                Media.library == library.id,
                Media.valid == True,
                _missing_content_hash_condition(supported_kinds),
            )
            .limit(1)
            .exists()
        ):
            return True
    return False


def backfill_missing_content_hashes(*, reporter) -> dict[str, Any]:
    """按各存储插件原生支持的哈希类型，补齐缺失的 content_md5/content_sha1/content_gcid。"""
    storage_by_library: dict[int, Any] = {}
    supported_by_library: dict[int, frozenset[ContentHashKind]] = {}
    aborted_libraries: set[int] = set()
    media_ids: list[int] = []
    failed_libraries = 0

    for library in MediaLibrary.select().order_by(MediaLibrary.id):
        if not (
            Media.select(Media.id)
            .where(Media.library == library.id, Media.valid == True)
            .exists()
        ):
            continue
        try:
            storage = _cached_storage(storage_by_library, library_handle_for(library))
        except Exception as exc:
            failed_libraries += 1
            logger.warning(
                "Media content hash backfill skipped library_id={} provider_key={} detail={}",
                library.id,
                library.provider_key,
                exc,
            )
            continue
        supported_kinds = supported_content_hashes_for(storage)
        if not supported_kinds:
            continue
        supported_by_library[library.id] = supported_kinds
        media_ids.extend(
            media_id
            for (media_id,) in (
                Media.select(Media.id)
                .where(
                    Media.library == library.id,
                    Media.valid == True,
                    _missing_content_hash_condition(supported_kinds),
                )
                .order_by(Media.id)
                .tuples()
            )
        )
    media_ids.sort()

    stats: dict[str, Any] = {
        "missing_media": len(media_ids),
        "updated_media": 0,
        "failed_media": 0,
        "skipped_media": 0,
        "incomplete_media": 0,
        "failed_libraries": failed_libraries,
    }

    def process(media_id: int) -> None:
        media = (
            Media.select(Media, MediaLibrary)
            .join(MediaLibrary)
            .where(Media.id == media_id, Media.valid == True)
            .get_or_none()
        )
        if media is None:
            stats["skipped_media"] += 1
            return
        if media.library_id in aborted_libraries:
            stats["skipped_media"] += 1
            return
        storage = storage_by_library.get(media.library_id)
        supported_kinds = supported_by_library.get(media.library_id)
        if storage is None or not supported_kinds:
            stats["skipped_media"] += 1
            return
        missing_kinds = {
            kind
            for kind in supported_kinds
            if not (getattr(media, _CONTENT_HASH_FIELDS[kind][0]) or "").strip()
        }
        if not missing_kinds:
            stats["skipped_media"] += 1
            return

        try:
            probed = storage.probe_content_hashes(media=media_handle_for(media))
        except ProviderUnavailableError:
            aborted_libraries.add(media.library_id)
            raise
        except ProviderOperationError as exc:
            if exc.code == "authentication_failed":
                aborted_libraries.add(media.library_id)
            raise
        if probed is None:
            stats["skipped_media"] += 1
            return
        if not isinstance(probed, MediaContentHashes):
            raise TypeError("provider returned invalid media content hashes")

        normalized = normalize_content_hashes(
            probed, allowed_kinds=supported_kinds, strict=True
        )
        updates = {
            attr: value
            for attr, value in normalized.items()
            if not (getattr(media, attr) or "").strip()
        }
        if not updates:
            stats["skipped_media"] += 1
            return

        # 哈希缓存不是用户可见的媒体修改，不推进 updated_at 改变列表排序。
        affected = (
            Media.update(**updates)
            .where(Media.id == media.id, Media.valid == True)
            .execute()
        )
        if affected != 1:
            stats["skipped_media"] += 1
            return
        stats["updated_media"] += 1
        still_incomplete = any(
            not (
                updates.get(_CONTENT_HASH_FIELDS[kind][0])
                or (getattr(media, _CONTENT_HASH_FIELDS[kind][0]) or "").strip()
            )
            for kind in supported_kinds
        )
        if still_incomplete:
            stats["incomplete_media"] += 1

    def emit_progress(completed: int) -> None:
        reporter.emit(
            current=completed,
            total=len(media_ids),
            text=translate(
                "tasks.media_content_hash_backfill.progress.completed",
                current=completed,
                total=len(media_ids),
                updated=stats["updated_media"],
                skipped=stats["skipped_media"],
                failed=stats["failed_media"],
                incomplete=stats["incomplete_media"],
            ),
            summary_patch=stats,
        )

    return _run_locked_media_batch(
        media_ids,
        task_label="Media content hash backfill",
        stats=stats,
        busy_key="skipped_media",
        process=process,
        emit_progress=emit_progress,
        emit_initial=True,
        reporter=reporter,
    )


# ---------------------------------------------------------------------------
# 2. 视频技术信息回填
# ---------------------------------------------------------------------------


def _missing_info_condition():
    return (
        Media.video_info.is_null(True)
        | (Media.duration_seconds <= 0)
        | Media.resolution.is_null(True)
        | (fn.TRIM(Media.resolution) == "")
    )


def _info_fields(value: Any) -> set[tuple]:
    if isinstance(value, dict):
        return {(key, *path) for key, item in value.items() for path in _info_fields(item)}
    if isinstance(value, list):
        return {(index, *path) for index, item in enumerate(value) for path in _info_fields(item)}
    if isinstance(value, str) and value.strip():
        return {()}
    if type(value) in (int, float) and value > 0:
        return {()}
    return set()


def _save_missing_info(media: Media, info: dict) -> tuple[bool, bool]:
    """在 MEDIA_LOCK 保护下写入缺失的视频技术信息，返回 (是否有更新, 是否仍缺字段)。"""
    container = info.get("container")
    video = info.get("video")
    duration = container.get("duration_seconds") if isinstance(container, dict) else None
    resolution = (
        normalize_media_resolution(f"{video.get('width')}x{video.get('height')}")
        if isinstance(video, dict)
        else None
    )

    updates: dict[Any, Any] = {}
    new_video_info = media.video_info
    new_duration = media.duration_seconds
    new_resolution = media.resolution

    if media.video_info is None or _info_fields(info) > _info_fields(media.video_info):
        updates[Media.video_info] = info
        new_video_info = info
    if media.duration_seconds <= 0 and type(duration) is int and duration > 0:
        updates[Media.duration_seconds] = duration
        new_duration = duration
    if not (media.resolution or "").strip() and resolution is not None:
        updates[Media.resolution] = resolution
        new_resolution = resolution

    if updates:
        updates[Media.updated_at] = utc_now_for_db()
        affected = (
            Media.update(updates)
            .where(Media.id == media.id, Media.valid == True)
            .execute()
        )
        if affected != 1:
            return False, False
    elif not (
        Media.select(Media.id)
        .where(Media.id == media.id, Media.valid == True)
        .exists()
    ):
        return False, False

    incomplete = (
        new_video_info is None
        or new_duration <= 0
        or not (new_resolution or "").strip()
    )
    return bool(updates), incomplete


def backfill_missing_video_infos(*, reporter) -> dict[str, Any]:
    """补齐时长和分辨率，并用更完整的探测结果更新媒体技术信息。"""
    media_ids = [
        media_id
        for (media_id,) in (
            Media.select(Media.id)
            .where(Media.valid == True, _missing_info_condition())
            .order_by(Media.id)
            .tuples()
        )
    ]
    stats: dict[str, Any] = {
        "missing_media": len(media_ids),
        "updated_media": 0,
        "failed_media": 0,
        "skipped_media": 0,
        "incomplete_media": 0,
    }
    storage_by_library: dict[int, Any] = {}

    def process(media_id: int) -> None:
        media = (
            Media.select(Media, MediaLibrary)
            .join(MediaLibrary)
            .where(Media.id == media_id, Media.valid == True, _missing_info_condition())
            .get_or_none()
        )
        if media is None:
            stats["skipped_media"] += 1
            return
        handle = media_handle_for(media)
        probe_video_info = getattr(
            _cached_storage(storage_by_library, handle.library), "probe_video_info", None
        )
        if not callable(probe_video_info):
            stats["skipped_media"] += 1
            return
        provider_video_info = probe_video_info(media=handle)
        if not isinstance(provider_video_info, dict) or not provider_video_info:
            raise ValueError("provider returned no valid media video info")
        updated, incomplete = _save_missing_info(media, provider_video_info)
        if updated:
            stats["updated_media"] += 1
            if incomplete:
                stats["incomplete_media"] += 1
        elif incomplete:
            raise ValueError("provider returned no usable missing media info")
        else:
            stats["skipped_media"] += 1

    def emit_progress(completed: int) -> None:
        reporter.emit(
            current=completed,
            total=len(media_ids),
            text=translate(
                "tasks.media_video_info_backfill.progress.completed",
                current=completed,
                total=len(media_ids),
                updated=stats["updated_media"],
                skipped=stats["skipped_media"],
                failed=stats["failed_media"],
                incomplete=stats["incomplete_media"],
            ),
            summary_patch=stats,
        )

    return _run_locked_media_batch(
        media_ids,
        task_label="Media video info backfill",
        stats=stats,
        busy_key="skipped_media",
        process=process,
        emit_progress=emit_progress,
        emit_initial=True,
    )


# ---------------------------------------------------------------------------
# 3. 存量单文件缩略图打包回填
# ---------------------------------------------------------------------------


def _read_pack_names(pack_path: Path) -> set[str] | None:
    try:
        with zipfile.ZipFile(pack_path) as archive:
            return set(archive.namelist())
    except (zipfile.BadZipFile, OSError):
        return None


def _remove_legacy_thumbnail_files(thumbnails_dir: Path) -> None:
    for entry in thumbnails_dir.iterdir():
        if entry.is_file() or entry.is_symlink():
            entry.unlink()
    try:
        thumbnails_dir.rmdir()
    except OSError:
        pass


def _pack_media_thumbnails(media_id: int, stats: dict[str, Any]) -> None:
    origins = [
        origin
        for (origin,) in (
            MediaThumbnail.select(Image.origin)
            .join(Image)
            .where(MediaThumbnail.media == media_id)
            .order_by(MediaThumbnail.offset.asc())
            .tuples()
        )
    ]
    if not origins:
        return

    image_root = media_image_root_path()
    thumbnails_dir = image_root / PurePosixPath(origins[0]).parent
    pack_relative = image_pack_relative_path(origins[0])
    if pack_relative is None:
        raise ValueError("thumbnail_pack_path_unexpected")
    pack_path = image_root / pack_relative

    if pack_path.is_file():
        if not thumbnails_dir.is_dir():
            stats["already_packed_media"] += 1
            return
        pack_names = _read_pack_names(pack_path)
        if pack_names is None or not all(
            PurePosixPath(origin).name in pack_names for origin in origins
        ):
            logger.warning(
                "Media thumbnail pack incomplete, keep legacy files media_id={} pack={}",
                media_id,
                pack_path,
            )
            stats["incomplete_media"] += 1
            return
        _remove_legacy_thumbnail_files(thumbnails_dir)
        stats["cleaned_media"] += 1
        return

    entries: list[tuple[str, Path]] = []
    for origin in origins:
        source = image_root / origin
        if not source.is_file() or source.stat().st_size <= 0:
            logger.warning(
                "Media thumbnail legacy file missing media_id={} path={}",
                media_id,
                origin,
            )
            stats["skipped_missing_files"] += 1
            return
        entries.append((PurePosixPath(origin).name, source))

    tmp_path = pack_path.with_name(f"{pack_path.name}.tmp-{uuid.uuid4().hex}")
    try:
        write_pack(tmp_path, entries)
        os.replace(tmp_path, pack_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    _remove_legacy_thumbnail_files(thumbnails_dir)
    stats["packed_media"] += 1


def backfill_media_thumbnail_packs(*, reporter) -> dict[str, Any]:
    """把存量单文件缩略图回填为包（手动任务）。"""
    media_ids = [
        media_id
        for (media_id,) in (
            MediaThumbnail.select(MediaThumbnail.media)
            .distinct()
            .order_by(MediaThumbnail.media)
            .tuples()
        )
    ]
    stats: dict[str, Any] = {
        "candidate_media": len(media_ids),
        "packed_media": 0,
        "cleaned_media": 0,
        "already_packed_media": 0,
        "skipped_missing_files": 0,
        "incomplete_media": 0,
        "skipped_busy": 0,
        "failed_media": 0,
    }

    def emit_progress(completed: int) -> None:
        reporter.emit(
            current=completed,
            total=len(media_ids),
            text=translate(
                "tasks.media_thumbnail_pack_backfill.progress.completed",
                current=completed,
                total=len(media_ids),
                packed=stats["packed_media"],
                cleaned=stats["cleaned_media"],
                skipped=stats["skipped_missing_files"] + stats["skipped_busy"],
                failed=stats["failed_media"],
            ),
            summary_patch=stats,
        )

    return _run_locked_media_batch(
        media_ids,
        task_label="Media thumbnail pack backfill",
        stats=stats,
        busy_key="skipped_busy",
        process=lambda media_id: _pack_media_thumbnails(media_id, stats),
        emit_progress=emit_progress,
        emit_initial=True,
    )


# ---------------------------------------------------------------------------
# 4. 媒体文件有效性巡检
# ---------------------------------------------------------------------------


def _library_media_query(library: MediaLibrary, max_media_id: int):
    return (
        Media.select()
        .where(Media.library == library, Media.id <= max_media_id)
        .order_by(Media.id)
    )


def _managed_ref_keys(library: MediaLibrary):
    storage = MEDIA_PROVIDER_REGISTRY.storage_for(library_handle_for(library))
    scan_managed_media_ref_keys = getattr(storage, "scan_managed_media_ref_keys", None)
    managed_media_ref_key = getattr(storage, "managed_media_ref_key", None)
    if not callable(scan_managed_media_ref_keys) or not callable(managed_media_ref_key):
        return None
    return managed_media_ref_key, scan_managed_media_ref_keys()


def _reconcile_media(
    media: Media,
    library_id: int,
    managed_inventory,
    stats: dict[str, Any],
) -> None:
    if managed_inventory is None:
        stats["skipped_media"] += 1
        return

    stats["scanned_media"] += 1
    managed_media_ref_key, managed_ref_keys = managed_inventory
    try:
        exists = managed_media_ref_key(media_ref=media.storage_ref) in managed_ref_keys
    except (ValueError, ProviderOperationError) as exc:
        stats["failed_media"] += 1
        logger.warning(
            "Media validity scan skipped invalid storage ref media_id={} library_id={} detail={}",
            media.id,
            library_id,
            exc,
        )
        return

    if media.valid == exists:
        stats["unchanged_media"] += 1
        return

    updates: dict[str, Any] = {"valid": exists, "updated_at": utc_now_for_db()}
    if exists:
        has_thumbnail = (
            MediaThumbnail.select(MediaThumbnail.id)
            .where(MediaThumbnail.media == media.id)
            .exists()
        )
        thumb_state = (
            Media.THUMBNAIL_STATE_SUCCEEDED if has_thumbnail else Media.THUMBNAIL_STATE_PENDING
        )
        updates.update(Media.thumbnail_reset_values(thumb_state))

    updated = (
        Media.update(**updates)
        .where(Media.id == media.id, Media.valid == media.valid)
        .execute()
    )
    if updated != 1:
        stats["skipped_media"] += 1
        return
    stats["updated_media"] += 1
    stats["revived_media" if exists else "invalidated_media"] += 1


def scan_media_validity(*, reporter) -> dict[str, Any]:
    """Reconcile stored Media validity against provider-managed file inventories."""
    max_media_id = Media.select(Media.id).order_by(Media.id.desc()).limit(1).scalar() or 0
    total_media = Media.select().where(Media.id <= max_media_id).count()
    stats: dict[str, Any] = {
        "total_media": total_media,
        "scanned_media": 0,
        "updated_media": 0,
        "unchanged_media": 0,
        "invalidated_media": 0,
        "revived_media": 0,
        "skipped_media": 0,
        "failed_media": 0,
        "scanned_libraries": 0,
        "unsupported_libraries": 0,
        "failed_libraries": 0,
    }
    completed = 0
    logger.info("Media validity scan started total_media={}", total_media)

    def emit_progress(completed_count: int) -> None:
        reporter.emit(
            current=completed_count,
            total=total_media,
            text=translate(
                "tasks.media_file_scan.progress.scanned",
                current=completed_count,
                total=total_media,
                unchanged=stats["unchanged_media"],
                invalidated=stats["invalidated_media"],
                revived=stats["revived_media"],
                failed=stats["failed_media"],
            ),
            summary_patch=stats,
        )
        if _should_log_progress(completed_count, total_media):
            logger.info(
                "Media validity scan progress completed={}/{} updated={} invalidated={} revived={} failed={}",
                completed_count,
                total_media,
                stats["updated_media"],
                stats["invalidated_media"],
                stats["revived_media"],
                stats["failed_media"],
            )

    for library in (
        MediaLibrary.select()
        .where(MediaLibrary.library_mode == "managed")
        .order_by(MediaLibrary.id)
    ):
        raise_if_task_cancelled(reporter)
        try:
            with media_operation_lock(LIBRARY_LOCK, library.id):
                library = MediaLibrary.get_or_none(MediaLibrary.id == library.id)
                if library is None:
                    continue
                media_items = _library_media_query(library, max_media_id)
                if not media_items.exists():
                    continue
                try:
                    managed_inventory = _managed_ref_keys(library)
                except Exception as exc:
                    stats["failed_libraries"] += 1
                    logger.warning(
                        "Media validity scan skipped library_id={} provider_key={} detail={}",
                        library.id,
                        library.provider_key,
                        exc,
                    )
                    managed_inventory = None
                else:
                    if managed_inventory is None:
                        stats["unsupported_libraries"] += 1
                    else:
                        stats["scanned_libraries"] += 1

                for media in media_items:
                    raise_if_task_cancelled(reporter)
                    completed += 1
                    _reconcile_media(media, library.id, managed_inventory, stats)
                    emit_progress(completed)
        except MediaOperationBusy:
            skipped = _library_media_query(library, max_media_id).count()
            stats["skipped_media"] += skipped
            completed += skipped
            emit_progress(completed)

    return stats


__all__ = [
    "MEDIA_CONTENT_HASH_BACKFILL_TASK_KEY",
    "MEDIA_FILE_HASH_BACKFILL_TASK_KEY",
    "MEDIA_FILE_SCAN_TASK_KEY",
    "MEDIA_THUMBNAIL_PACK_BACKFILL_TASK_KEY",
    "MEDIA_VIDEO_INFO_BACKFILL_TASK_KEY",
    "backfill_media_thumbnail_packs",
    "backfill_missing_content_hashes",
    "backfill_missing_file_hashes",
    "backfill_missing_video_infos",
    "has_missing_content_hashes",
    "scan_media_validity",
]
