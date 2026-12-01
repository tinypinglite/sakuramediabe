"""媒体巡检与批量回填维护任务（文件哈希、技术信息、缩略图打包、有效性巡检）。"""

from __future__ import annotations

import os
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from loguru import logger
from peewee import fn

from src.common.image_store import write_pack
from src.common.media_formats import normalize_media_resolution
from src.common.media_paths import image_pack_relative_path, media_image_root_path
from src.common.runtime_time import utc_now_for_db
from src.i18n import translate
from src.model import Image, Media, MediaLibrary, MediaThumbnail, get_database
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderOperationError,
)
from src.service.playback.operation_locks import (
    LIBRARY_LOCK,
    MEDIA_LOCK,
    MediaOperationBusy,
    media_operation_lock,
)
from src.service.playback.provider_helpers import library_handle_for, media_handle_for

MEDIA_FILE_HASH_BACKFILL_TASK_KEY = "media_file_hash_backfill"
MEDIA_VIDEO_INFO_BACKFILL_TASK_KEY = "media_video_info_backfill"
MEDIA_THUMBNAIL_PACK_BACKFILL_TASK_KEY = "media_thumbnail_pack_backfill"
MEDIA_FILE_SCAN_TASK_KEY = "media_file_scan"


def _cached_storage(storage_by_library: dict[int, Any], handle) -> Any:
    storage = storage_by_library.get(handle.library.library_id)
    if storage is None:
        storage = MEDIA_PROVIDER_REGISTRY.storage_for(handle.library)
        storage_by_library[handle.library.library_id] = storage
    return storage


def _should_log_progress(completed: int, total: int) -> bool:
    step = max(total // 20, 1)
    return completed == 1 or completed % step == 0


# ---------------------------------------------------------------------------
# 1. 空文件哈希补算
# ---------------------------------------------------------------------------


def _missing_file_hash_condition():
    return Media.file_hash.is_null(True) | (Media.file_hash == "")


def backfill_missing_file_hashes(*, reporter) -> dict[str, Any]:
    media_ids = [
        int(media_id)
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
    logger.info("Media file hash backfill started missing_media={}", len(media_ids))

    for completed, media_id in enumerate(media_ids, start=1):
        if _should_log_progress(completed, len(media_ids)):
            logger.info(
                "Media file hash backfill progress completed={}/{} updated={} skipped={} failed={}",
                completed,
                len(media_ids),
                stats["updated_media"],
                stats["skipped_media"],
                stats["failed_media"],
            )
        try:
            with media_operation_lock(MEDIA_LOCK, media_id):
                media = (
                    Media.select(Media, MediaLibrary)
                    .join(MediaLibrary)
                    .where(Media.id == media_id, _missing_file_hash_condition())
                    .get_or_none()
                )
                if media is None:
                    stats["skipped_media"] += 1
                else:
                    handle = media_handle_for(media)
                    storage = _cached_storage(storage_by_library, handle)
                    file_hash = storage.compute_file_hash(media=handle)
                    if not isinstance(file_hash, str) or not file_hash:
                        raise ValueError("provider returned an invalid media file hash")
                    media.file_hash = file_hash
                    media.save(only=[Media.file_hash])
                    stats["updated_media"] += 1
        except MediaOperationBusy:
            stats["skipped_media"] += 1
        except Exception as exc:
            stats["failed_media"] += 1
            logger.warning("Media file hash backfill failed media_id={} detail={}", media_id, exc)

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

    return stats


# ---------------------------------------------------------------------------
# 2. 视频技术信息回填
# ---------------------------------------------------------------------------


def _missing_duration_condition():
    return Media.duration_seconds <= 0


def _missing_resolution_condition():
    return Media.resolution.is_null(True) | (fn.TRIM(Media.resolution) == "")


def _missing_info_condition():
    return (
        Media.video_info.is_null(True)
        | _missing_duration_condition()
        | _missing_resolution_condition()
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


def _save_missing_info(media: Media, info: dict) -> bool:
    container = info.get("container")
    video = info.get("video")
    duration = container.get("duration_seconds") if isinstance(container, dict) else None
    resolution = (
        normalize_media_resolution(f"{video.get('width')}x{video.get('height')}")
        if isinstance(video, dict)
        else None
    )
    values = []
    if media.video_info is None:
        values.append((Media.video_info, Media.video_info.is_null(True), info))
    elif _info_fields(info) > _info_fields(media.video_info):
        values.append((Media.video_info, Media.video_info == media.video_info, info))
    if type(duration) is int and duration > 0:
        values.append((Media.duration_seconds, _missing_duration_condition(), duration))
    if resolution is not None:
        values.append((Media.resolution, _missing_resolution_condition(), resolution))

    updated = False
    # 技术信息须与探测前一致，其他字段须仍缺失，避免覆盖并发写入。
    with get_database().atomic():
        for field, condition, value in values:
            count = (
                Media.update({field: value, Media.updated_at: utc_now_for_db()})
                .where(Media.id == media.id, Media.valid == True, condition)
                .execute()
            )
            updated = updated or count > 0
    return updated


def backfill_missing_video_infos(*, reporter) -> dict[str, Any]:
    """补齐时长和分辨率，并用更完整的探测结果更新媒体技术信息。"""
    media_ids = [
        int(media_id)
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
    logger.info("Media video info backfill started missing_media={}", len(media_ids))

    def emit_completed(completed: int) -> None:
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

    emit_completed(0)
    for completed, media_id in enumerate(media_ids, start=1):
        if _should_log_progress(completed, len(media_ids)):
            logger.info(
                "Media video info backfill progress completed={}/{} updated={} skipped={} failed={}",
                completed,
                len(media_ids),
                stats["updated_media"],
                stats["skipped_media"],
                stats["failed_media"],
            )
        reporter.emit(
            current=completed - 1,
            total=len(media_ids),
            text=translate(
                "tasks.media_video_info_backfill.progress.probing",
                current=completed,
                total=len(media_ids),
                updated=stats["updated_media"],
                failed=stats["failed_media"],
                skipped=stats["skipped_media"],
            ),
            summary_patch=stats,
        )
        try:
            with media_operation_lock(MEDIA_LOCK, media_id):
                media = (
                    Media.select(Media, MediaLibrary)
                    .join(MediaLibrary)
                    .where(
                        Media.id == media_id,
                        Media.valid == True,
                        _missing_info_condition(),
                    )
                    .get_or_none()
                )
                if media is None:
                    stats["skipped_media"] += 1
                else:
                    handle = media_handle_for(media)
                    storage = _cached_storage(storage_by_library, handle)
                    probe_video_info = getattr(storage, "probe_video_info", None)
                    if not callable(probe_video_info):
                        stats["skipped_media"] += 1
                    else:
                        provider_video_info = probe_video_info(media=handle)
                        if not isinstance(provider_video_info, dict) or not provider_video_info:
                            raise ValueError("provider returned no valid media video info")
                        updated = _save_missing_info(media, provider_video_info)
                        incomplete = (
                            Media.select()
                            .where(
                                Media.id == media.id,
                                Media.valid == True,
                                _missing_info_condition(),
                            )
                            .exists()
                        )
                        if updated:
                            stats["updated_media"] += 1
                            if incomplete:
                                stats["incomplete_media"] += 1
                        elif incomplete:
                            raise ValueError("provider returned no usable missing media info")
                        else:
                            stats["skipped_media"] += 1
        except MediaOperationBusy:
            stats["skipped_media"] += 1
        except Exception as exc:
            stats["failed_media"] += 1
            logger.warning("Media video_info backfill failed media_id={} detail={}", media_id, exc)

        emit_completed(completed)

    return stats


# ---------------------------------------------------------------------------
# 3. 存量单文件缩略图打包回填
# ---------------------------------------------------------------------------


def _read_pack_sizes(pack_path: Path) -> dict[str, int] | None:
    try:
        with zipfile.ZipFile(pack_path) as archive:
            return {info.filename: info.file_size for info in archive.infolist()}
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
    rows = [
        (int(offset), origin)
        for offset, origin in (
            MediaThumbnail.select(MediaThumbnail.offset, Image.origin)
            .join(Image)
            .where(MediaThumbnail.media == media_id)
            .order_by(MediaThumbnail.offset.asc())
            .tuples()
        )
    ]
    if not rows:
        return

    image_root = media_image_root_path()
    origins = [origin for _, origin in rows]
    thumbnails_dir = image_root / PurePosixPath(origins[0]).parent
    pack_relative = image_pack_relative_path(origins[0])
    if pack_relative is None:
        raise ValueError("thumbnail_pack_path_unexpected")
    pack_path = image_root / pack_relative

    if pack_path.is_file():
        if not thumbnails_dir.is_dir():
            stats["already_packed_media"] += 1
            return
        pack_sizes = _read_pack_sizes(pack_path)
        if pack_sizes is None or not all(
            PurePosixPath(origin).name in pack_sizes for origin in origins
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
    for _, origin in rows:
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
        pack_sizes = _read_pack_sizes(tmp_path)
        if pack_sizes is None or not all(
            pack_sizes.get(entry_name) == source.stat().st_size
            for entry_name, source in entries
        ):
            raise RuntimeError("thumbnail_pack_self_check_failed")
        os.replace(tmp_path, pack_path)
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        logger.warning("Media thumbnail pack backfill failed media_id={} detail={}", media_id, exc)
        stats["failed_media"] += 1
        return

    _remove_legacy_thumbnail_files(thumbnails_dir)
    stats["packed_media"] += 1


def backfill_media_thumbnail_packs(*, reporter) -> dict[str, Any]:
    """把存量单文件缩略图回填为包（手动任务）。"""
    media_ids = [
        int(media_id)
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
    logger.info("Media thumbnail pack backfill started candidate_media={}", len(media_ids))

    def emit_completed(completed: int) -> None:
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

    emit_completed(0)
    for completed, media_id in enumerate(media_ids, start=1):
        if _should_log_progress(completed, len(media_ids)):
            logger.info(
                "Media thumbnail pack backfill progress completed={}/{} packed={} cleaned={} skipped_missing={} skipped_busy={} failed={}",
                completed,
                len(media_ids),
                stats["packed_media"],
                stats["cleaned_media"],
                stats["skipped_missing_files"],
                stats["skipped_busy"],
                stats["failed_media"],
            )
        reporter.emit(
            current=completed - 1,
            total=len(media_ids),
            text=translate(
                "tasks.media_thumbnail_pack_backfill.progress.processing",
                current=completed,
                total=len(media_ids),
                packed=stats["packed_media"],
                failed=stats["failed_media"],
            ),
            summary_patch=stats,
        )
        try:
            with media_operation_lock(MEDIA_LOCK, media_id):
                _pack_media_thumbnails(media_id, stats)
        except MediaOperationBusy:
            stats["skipped_busy"] += 1
        except Exception as exc:
            stats["failed_media"] += 1
            logger.warning("Media thumbnail pack backfill failed media_id={} detail={}", media_id, exc)

        emit_completed(completed)

    return stats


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

    valid_before = bool(media.valid)
    if valid_before == exists:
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
        .where(Media.id == media.id, Media.valid == valid_before)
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

    for library in MediaLibrary.select().order_by(MediaLibrary.id):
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
    "MEDIA_FILE_HASH_BACKFILL_TASK_KEY",
    "MEDIA_FILE_SCAN_TASK_KEY",
    "MEDIA_THUMBNAIL_PACK_BACKFILL_TASK_KEY",
    "MEDIA_VIDEO_INFO_BACKFILL_TASK_KEY",
    "backfill_media_thumbnail_packs",
    "backfill_missing_file_hashes",
    "backfill_missing_video_infos",
    "scan_media_validity",
]
