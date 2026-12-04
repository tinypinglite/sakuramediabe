"""孤儿时刻认领任务：把失去 media 的 JAV 时刻重新挂到同番号的有效媒体上。"""

from __future__ import annotations

from typing import Any

from loguru import logger

from src.i18n import translate
from src.model import Media, MediaPoint, Movie, get_database
from src.service.catalog import image_cleanup_service
from src.service.playback import media_state_migration_service
from src.service.playback.operation_locks import (
    MOVIE_MEDIA_LOCK,
    MediaOperationBusy,
    media_operation_lock,
)

MEDIA_POINT_CLAIM_TASK_KEY = "media_point_claim"

# 缩略图还在生成时认领会让时刻拿不到 thumbnail 关联，且之后没有回填入口，等下一轮再认领。
_THUMBNAIL_PENDING_STATES = frozenset(
    {Media.THUMBNAIL_STATE_PENDING, Media.THUMBNAIL_STATE_RETRY_WAIT}
)


def _claimable_movie_numbers() -> list[str]:
    """有孤儿时刻且同番号存在有效媒体的番号。"""
    query = (
        MediaPoint.select(MediaPoint.movie_number)
        .join(Media, on=(Media.movie == MediaPoint.movie_number))
        .where(
            MediaPoint.media.is_null(True),
            Media.valid == True,
        )
        .distinct()
        .order_by(MediaPoint.movie_number)
        .tuples()
    )
    return [movie_number for (movie_number,) in query]


def _claim_movie(movie_number: str, stats: dict[str, Any]) -> None:
    movie = Movie.get_or_none(Movie.movie_number == movie_number)
    if movie is None:
        return
    with media_operation_lock(MOVIE_MEDIA_LOCK, movie.id):
        target = media_state_migration_service.resolve_best_media(movie_number)
        if target is None:
            return
        if target.thumbnail_generation_state in _THUMBNAIL_PENDING_STATES:
            stats["waiting_thumbnail_movies"] += 1
            return
        with get_database().atomic():
            result = media_state_migration_service.migrate_orphan_points(target)
    # 数据库已提交，残留的孤儿图片文件不应让这部影片的认领结果被记成失败。
    stats["claimed_points"] += result.points_migrated
    stats["merged_points"] += result.points_merged
    stats["out_of_range_points"] += result.points_skipped_out_of_range
    try:
        image_cleanup_service.delete_obsolete_image_files(result.obsolete_image_paths)
    except OSError as exc:
        logger.warning(
            "Media point claim image cleanup failed movie_number={} detail={}",
            movie_number,
            exc,
        )
    logger.info(
        "Media point claim movie_number={} target_media_id={} claimed={} merged={} out_of_range={}",
        movie_number,
        target.id,
        result.points_migrated,
        result.points_merged,
        result.points_skipped_out_of_range,
    )


def claim_orphan_points(*, reporter) -> dict[str, Any]:
    movie_numbers = _claimable_movie_numbers()
    total = len(movie_numbers)
    stats: dict[str, Any] = {
        "orphan_points": MediaPoint.select()
        .where(MediaPoint.media.is_null(True), MediaPoint.movie_number.is_null(False))
        .count(),
        "claimable_movies": total,
        "claimed_points": 0,
        "merged_points": 0,
        "out_of_range_points": 0,
        "waiting_thumbnail_movies": 0,
        "busy_movies": 0,
        "failed_movies": 0,
    }
    logger.info("Media point claim started stats={}", stats)

    def emit_progress(completed: int) -> None:
        reporter.emit(
            current=completed,
            total=total,
            text=translate(
                "tasks.media_point_claim.progress.completed",
                current=completed,
                total=total,
                claimed=stats["claimed_points"],
                merged=stats["merged_points"],
                out_of_range=stats["out_of_range_points"],
                failed=stats["failed_movies"],
            ),
            summary_patch=stats,
        )

    for completed, movie_number in enumerate(movie_numbers, start=1):
        try:
            _claim_movie(movie_number, stats)
        except MediaOperationBusy:
            stats["busy_movies"] += 1
        except Exception as exc:
            stats["failed_movies"] += 1
            logger.warning(
                "Media point claim failed movie_number={} detail={}", movie_number, exc
            )
        emit_progress(completed)

    logger.info("Media point claim finished stats={}", stats)
    return stats


__all__ = ["MEDIA_POINT_CLAIM_TASK_KEY", "claim_orphan_points"]
