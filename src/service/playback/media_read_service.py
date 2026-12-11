"""媒体只读装配：列表摘要、影片/视频详情媒体列表与观看趋势统计。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta

from peewee import JOIN, fn

from src.common import build_signed_media_url
from src.common.runtime_time import (
    get_runtime_timezone,
    runtime_now,
    to_db_utc_naive,
    to_runtime_local_naive,
)
from src.model import (
    Image,
    Media,
    MediaLibrary,
    MediaPoint,
    MediaProgress,
    Movie,
    VideoItem,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderUnavailableError,
)
from src.schema.catalog.actors import ImageResource
from src.schema.catalog.movies import (
    MovieMediaPointResource,
    MovieMediaProgressResource,
    MovieMediaResource,
)
from src.schema.common.media import MediaSummaryResource
from src.schema.system.status import (
    StatusWatchTrendBucket,
    StatusWatchTrendGranularity,
    StatusWatchTrendRange,
    StatusWatchTrendResource,
)
from src.service.catalog.movie_query_service import is_watch_finished
from src.service.playback import media_tag_service

WATCH_TREND_DAY_COUNTS = {
    StatusWatchTrendRange.LAST_7_DAYS: 7,
    StatusWatchTrendRange.LAST_30_DAYS: 30,
    StatusWatchTrendRange.LAST_90_DAYS: 90,
}
WATCH_TREND_LAST_YEAR_MONTHS = 12


def list_movie_media_summaries(
    movie_numbers: Sequence[str],
) -> dict[str, list[MediaSummaryResource]]:
    """只查询当前页影片的展示字段；媒体库一起取出，避免外键懒加载。"""
    if not movie_numbers:
        return {}
    rows = list(
        Media.select(
            Media.movie.alias("movie_number"),
            Media.id,
            Media.library.alias("library_id"),
            MediaLibrary.name.alias("library_name"),
            MediaLibrary.library_mode,
            MediaLibrary.provider_key,
            Media.file_name,
            Media.resolution,
            Media.file_size_bytes,
            Media.duration_seconds,
            Media.video_info,
            Media.valid,
            Media.is_media_tags_manually_managed,
        )
        .join(MediaLibrary, JOIN.LEFT_OUTER)
        .where(Media.movie.in_(set(movie_numbers)))
        .order_by(Media.movie, Media.id)
        .dicts()
    )
    tags_by_media_id = media_tag_service.list_briefs_by_media_ids(
        [int(row["id"]) for row in rows]
    )
    summaries: dict[str, list[MediaSummaryResource]] = {}
    for row in rows:
        row["tags"] = tags_by_media_id.get(int(row["id"]), [])
        summaries.setdefault(row["movie_number"], []).append(
            MediaSummaryResource.model_validate(row)
        )
    return summaries


def _point_resource(point: MediaPoint) -> MovieMediaPointResource:
    return MovieMediaPointResource(
        point_id=point.id,
        media_id=point.media_id,
        thumbnail_id=point.thumbnail_id,
        offset_seconds=point.offset_seconds,
        image=ImageResource.from_attributes_model(point.image),
    )


def list_movie_points(
    movie_number: str, media_items: Sequence[MovieMediaResource]
) -> list[MovieMediaPointResource]:
    """影片级时刻：各媒体时刻在前，孤儿时刻在后。

    孤儿时刻与现有时刻位置相同时不返回，与孤儿认领的合并规则一致。
    """
    points = [point for media in media_items for point in media.points]
    seen_offsets = {point.offset_seconds for point in points}
    orphans = (
        MediaPoint.select(MediaPoint, Image)
        .join(Image)
        .where(MediaPoint.media.is_null(True), MediaPoint.movie_number == movie_number)
        .order_by(MediaPoint.id)
    )
    for orphan in orphans:
        if orphan.offset_seconds in seen_offsets:
            continue
        seen_offsets.add(orphan.offset_seconds)
        points.append(_point_resource(orphan))
    return points


def list_media_detail_items(
    *,
    movie: Movie | None = None,
    video_item: VideoItem | None = None,
    include_tags: bool = False,
) -> list[MovieMediaResource]:
    """统一影片详情与视频详情的媒体列表装配（进度、时刻、标签、媒体库名与签名播放地址）。"""
    if (movie is None) == (video_item is None):
        raise ValueError("Exactly one of movie or video_item must be provided")
    owner_filter = (
        (Media.movie == movie) if movie is not None else (Media.video_item == video_item)
    )
    media_items = list(
        Media.select(Media, MediaLibrary)
        .join(MediaLibrary, JOIN.LEFT_OUTER)
        .where(owner_filter)
        .order_by(Media.id)
    )
    if not media_items:
        return []

    media_ids = [media.id for media in media_items]
    tags_by_media_id = (
        media_tag_service.list_briefs_by_media_ids(media_ids) if include_tags else {}
    )
    progress_items = {
        progress.media_id: progress
        for progress in MediaProgress.select(MediaProgress).where(
            MediaProgress.media.in_(media_ids)
        )
    }
    points_by_media_id: dict[int, list[MovieMediaPointResource]] = {}
    for point in (
        MediaPoint.select(MediaPoint, Image)
        .join(Image)
        .where(MediaPoint.media.in_(media_ids))
        .order_by(MediaPoint.media, MediaPoint.id)
    ):
        points_by_media_id.setdefault(point.media_id, []).append(_point_resource(point))

    resources: list[MovieMediaResource] = []
    for media in media_items:
        progress = progress_items.get(media.id)
        media.progress = (
            None
            if progress is None
            else MovieMediaProgressResource(
                last_position_seconds=progress.position_seconds,
                last_watched_at=progress.last_watched_at,
                finished=is_watch_finished(
                    progress.position_seconds, media.duration_seconds
                ),
            )
        )
        media.points = points_by_media_id.get(media.id, [])
        if include_tags:
            media.tags = tags_by_media_id.get(media.id, [])
        try:
            bundle = MEDIA_PROVIDER_REGISTRY.require(media.library.provider_key)
        except ProviderUnavailableError:
            media.play_url = ""
            media.playback_deliveries = []
        else:
            media.play_url = (
                build_signed_media_url(media.id, delivery=bundle.playback_deliveries[0])
                if media.valid
                else ""
            )
            media.playback_deliveries = list(bundle.playback_deliveries)
        media.library_name = media.library.name
        media.library_mode = media.library.library_mode
        media.provider_key = media.library.provider_key
        resources.append(MovieMediaResource.from_attributes_model(media))
    return resources


def _shift_month(source: date, months: int) -> date:
    month_index = source.year * 12 + (source.month - 1) + months
    return date(month_index // 12, month_index % 12 + 1, 1)


def _period_key(local_time: date | datetime, granularity: StatusWatchTrendGranularity) -> str:
    if granularity is StatusWatchTrendGranularity.DAY:
        return local_time.date().isoformat()
    return f"{local_time.year:04d}-{local_time.month:02d}"


def _build_periods(
    start_local_date: date | None,
    today: date,
    granularity: StatusWatchTrendGranularity,
) -> list[str]:
    if start_local_date is None:
        return []
    periods: list[str] = []
    if granularity is StatusWatchTrendGranularity.DAY:
        cursor = start_local_date
        while cursor <= today:
            periods.append(cursor.isoformat())
            cursor += timedelta(days=1)
        return periods

    last_month = date(today.year, today.month, 1)
    cursor = date(start_local_date.year, start_local_date.month, 1)
    while cursor <= last_month:
        periods.append(_period_key(cursor, granularity))
        cursor = _shift_month(cursor, 1)
    return periods


def get_watch_trend(range_value: StatusWatchTrendRange) -> StatusWatchTrendResource:
    """按最后观看时间聚合播放域观看分布。"""
    runtime_timezone = get_runtime_timezone()
    today = runtime_now().date()
    granularity = (
        StatusWatchTrendGranularity.DAY
        if range_value in WATCH_TREND_DAY_COUNTS
        else StatusWatchTrendGranularity.MONTH
    )
    watched_condition = (MediaProgress.position_seconds > 0) & MediaProgress.last_watched_at.is_null(
        False
    )

    day_count = WATCH_TREND_DAY_COUNTS.get(range_value)
    if day_count is not None:
        start_local_date: date | None = today - timedelta(days=day_count - 1)
    elif range_value is StatusWatchTrendRange.LAST_YEAR:
        start_local_date = _shift_month(
            date(today.year, today.month, 1), -(WATCH_TREND_LAST_YEAR_MONTHS - 1)
        )
    else:
        earliest = (
            MediaProgress.select(fn.MIN(MediaProgress.last_watched_at))
            .where(watched_condition)
            .scalar()
        )
        start_local_date = None if earliest is None else to_runtime_local_naive(earliest).date()

    bucket_movies: dict[str, set[str]] = {}
    if start_local_date is not None:
        window_start_utc = to_db_utc_naive(
            datetime.combine(start_local_date, datetime.min.time()),
            assume_tz=runtime_timezone,
        )
        window_end_utc = to_db_utc_naive(
            datetime.combine(today + timedelta(days=1), datetime.min.time()),
            assume_tz=runtime_timezone,
        )
        rows = (
            MediaProgress.select(MediaProgress.last_watched_at, Media.movie)
            .join(Media)
            .where(
                watched_condition
                & Media.movie.is_null(False)
                & (MediaProgress.last_watched_at >= window_start_utc)
                & (MediaProgress.last_watched_at < window_end_utc)
            )
            .tuples()
        )
        for watched_at, movie_number in rows:
            period = _period_key(to_runtime_local_naive(watched_at), granularity)
            bucket_movies.setdefault(period, set()).add(movie_number)

    buckets = [
        StatusWatchTrendBucket(period=period, count=len(bucket_movies.get(period, ())))
        for period in _build_periods(start_local_date, today, granularity)
    ]
    return StatusWatchTrendResource(
        range=range_value,
        granularity=granularity,
        watched_movie_count=len(
            {number for numbers in bucket_movies.values() for number in numbers}
        ),
        buckets=buckets,
    )


__all__ = [
    "WATCH_TREND_DAY_COUNTS",
    "WATCH_TREND_LAST_YEAR_MONTHS",
    "get_watch_trend",
    "list_media_detail_items",
    "list_movie_media_summaries",
    "list_movie_points",
]
