"""Move user playback state between JAV media versions."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from src.model import (
    Image,
    Media,
    MediaLibrary,
    MediaPoint,
    MediaProgress,
    MediaThumbnail,
    MomentCollectionItem,
)
from src.service.catalog import image_cleanup_service

_RESOLUTION_PATTERN = re.compile(r"^(\d+)x(\d+)$")
_RESOLUTION_THRESHOLDS = (
    (7680, 0, 7),
    (3840, 0, 6),
    (0, 1440, 5),
    (0, 1080, 4),
    (0, 720, 3),
    (0, 480, 2),
    (0, 360, 1),
)


@dataclass(slots=True)
class MediaStateMigrationResult:
    target_media_id: int
    progress_migrated: bool = False
    points_migrated: int = 0
    points_merged: int = 0
    points_skipped_out_of_range: int = 0
    obsolete_image_paths: set[str] = field(default_factory=set)


def _effective_bit_rate(media: Media) -> int:
    raw_bit_rate: Any = None
    video_info = media.video_info
    if isinstance(video_info, Mapping):
        video = video_info.get("video")
        if isinstance(video, Mapping):
            raw_bit_rate = video.get("bit_rate")
    try:
        measured = int(float(raw_bit_rate))
    except (TypeError, ValueError, OverflowError):
        measured = 0
    if measured > 0:
        return measured

    duration_seconds = media.duration_seconds or 0
    file_size_bytes = media.file_size_bytes or 0
    if duration_seconds > 0 and file_size_bytes > 0:
        return round(file_size_bytes * 8 / duration_seconds)
    return 0


def _resolution_level(resolution: str | None) -> int:
    if not resolution:
        return 0
    match = _RESOLUTION_PATTERN.fullmatch(resolution.strip())
    if match is None:
        return 0
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        return 0
    for min_width, min_height, level in _RESOLUTION_THRESHOLDS:
        if width >= min_width and height >= min_height:
            return level
    return 0


def _target_sort_key(media: Media) -> tuple[int, int, int, int, float, int]:
    return (
        _effective_bit_rate(media),
        _resolution_level(media.resolution),
        media.file_size_bytes or 0,
        1 if media.library.provider_key == "local" else 0,
        media.created_at.timestamp() if media.created_at else 0.0,
        media.id,
    )


def map_progress_position(
    position_seconds: int,
    source_duration_seconds: int,
    target_duration_seconds: int,
) -> int:
    position_seconds = max(0, int(position_seconds))
    if (
        source_duration_seconds <= 0
        or target_duration_seconds <= 0
        or abs(source_duration_seconds - target_duration_seconds) <= 1
    ):
        mapped = position_seconds
    else:
        mapped = round(position_seconds * target_duration_seconds / source_duration_seconds)
    if target_duration_seconds > 0:
        mapped = min(mapped, target_duration_seconds)
    return max(0, mapped)


def resolve_best_media(
    movie_number: str,
    *,
    excluded_media_ids: frozenset[int] = frozenset(),
) -> Media | None:
    query = (
        Media.select(Media, MediaLibrary)
        .join(MediaLibrary)
        .where(Media.movie == movie_number, Media.valid == True)
    )
    if excluded_media_ids:
        query = query.where(Media.id.not_in(list(excluded_media_ids)))
    candidates = list(query)
    return max(candidates, key=_target_sort_key) if candidates else None


def resolve_target_media(
    source: Media,
    *,
    excluded_media_ids: frozenset[int] = frozenset(),
) -> Media | None:
    if not source.movie_number:
        return None
    return resolve_best_media(
        source.movie_number,
        excluded_media_ids=excluded_media_ids | {source.id},
    )


def _migrate_progress(source: Media, target: Media) -> bool:
    source_progress = MediaProgress.get_or_none(MediaProgress.media == source.id)
    if source_progress is None or source_progress.position_seconds <= 0:
        return False

    target_progress = MediaProgress.get_or_none(MediaProgress.media == target.id)
    if target_progress is not None:
        source_watched_at = source_progress.last_watched_at
        target_watched_at = target_progress.last_watched_at
        if source_watched_at is None or (
            target_watched_at is not None and source_watched_at <= target_watched_at
        ):
            return False

    position_seconds = map_progress_position(
        source_progress.position_seconds,
        source.duration_seconds,
        target.duration_seconds,
    )
    if target_progress is None:
        MediaProgress.create(
            media=target,
            position_seconds=position_seconds,
            last_watched_at=source_progress.last_watched_at,
            created_at=source_progress.created_at,
            updated_at=source_progress.updated_at,
        )
    else:
        target_progress.position_seconds = position_seconds
        target_progress.last_watched_at = source_progress.last_watched_at
        target_progress.save(
            only=[MediaProgress.position_seconds, MediaProgress.last_watched_at]
        )
    return True


def _merge_point_collections(source_point: MediaPoint, target_point: MediaPoint) -> None:
    for item in MomentCollectionItem.select().where(
        MomentCollectionItem.point == source_point.id
    ):
        existing = MomentCollectionItem.get_or_none(
            (MomentCollectionItem.collection == item.collection)
            & (MomentCollectionItem.point == target_point.id)
        )
        if existing is None:
            item.point = target_point
            item.save(only=[MomentCollectionItem.point])
        else:
            item.delete_instance()


def _load_points(condition) -> list[MediaPoint]:
    return list(
        MediaPoint.select(MediaPoint, Image)
        .join(Image)
        .where(condition)
        .order_by(MediaPoint.id)
    )


def _migrate_points(
    source_points: list[MediaPoint], target: Media
) -> tuple[int, int, int, set[str]]:
    target_thumbnails = {
        thumbnail.offset: thumbnail
        for thumbnail in MediaThumbnail.select().where(MediaThumbnail.media == target.id)
    }
    target_points: dict[int, MediaPoint] = {}
    for point in (
        MediaPoint.select().where(MediaPoint.media == target.id).order_by(MediaPoint.id)
    ):
        target_points.setdefault(point.offset_seconds, point)

    migrated = 0
    merged = 0
    skipped = 0
    obsolete_image_paths: set[str] = set()
    for point in source_points:
        if target.duration_seconds > 0 and point.offset_seconds > target.duration_seconds:
            skipped += 1
            continue

        duplicate = target_points.get(point.offset_seconds)
        if duplicate is not None:
            _merge_point_collections(point, duplicate)
            image = point.image
            point.delete_instance()
            obsolete_image_paths |= image_cleanup_service.delete_image_record_if_unused(image)
            merged += 1
            continue

        point.media = target
        point.movie_number = target.movie_number
        point.video_item_id = None
        point.thumbnail = target_thumbnails.get(point.offset_seconds)
        point.save(
            only=[
                MediaPoint.media,
                MediaPoint.movie_number,
                MediaPoint.video_item_id,
                MediaPoint.thumbnail,
            ]
        )
        target_points[point.offset_seconds] = point
        migrated += 1

    return migrated, merged, skipped, obsolete_image_paths


def migrate_media_state(source: Media, target: Media) -> MediaStateMigrationResult:
    if (
        source.id == target.id
        or source.movie_number != target.movie_number
        or not target.valid
    ):
        raise ValueError("invalid media state migration target")

    result = MediaStateMigrationResult(target_media_id=target.id)
    result.progress_migrated = _migrate_progress(source, target)
    (
        result.points_migrated,
        result.points_merged,
        result.points_skipped_out_of_range,
        result.obsolete_image_paths,
    ) = _migrate_points(_load_points(MediaPoint.media == source.id), target)
    return result


def migrate_orphan_points(target: Media) -> MediaStateMigrationResult:
    """把同番号下失去 media 的孤儿时刻挂到 target，规则与删除媒体时的迁移一致。"""
    if not target.movie_number or not target.valid:
        raise ValueError("invalid orphan point migration target")

    result = MediaStateMigrationResult(target_media_id=target.id)
    orphan_points = _load_points(
        MediaPoint.media.is_null(True) & (MediaPoint.movie_number == target.movie_number)
    )
    (
        result.points_migrated,
        result.points_merged,
        result.points_skipped_out_of_range,
        result.obsolete_image_paths,
    ) = _migrate_points(orphan_points, target)
    return result


__all__ = [
    "MediaStateMigrationResult",
    "map_progress_position",
    "migrate_media_state",
    "migrate_orphan_points",
    "resolve_best_media",
    "resolve_target_media",
]
