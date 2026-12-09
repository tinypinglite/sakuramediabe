"""系统总览与洞察聚合服务（观看趋势委托 playback 域、图搜探针委托 discovery 域）。"""

from __future__ import annotations

import os

from peewee import fn

from src.common.media_import_status import (
    IMPORT_STATUS_COMPLETED,
    IMPORT_STATUS_SKIPPED,
    UNFINISHED_IMPORT_STATUSES,
)
from src.model import (
    SYSTEM_PLAYLIST_KINDS,
    Actor,
    ClipCollection,
    ClipCollectionItem,
    DownloadTask,
    Media,
    MediaLibrary,
    MomentCollection,
    MomentCollectionItem,
    Movie,
    Playlist,
    PlaylistMovie,
    VideoCollection,
    VideoCollectionItem,
)
from src.schema.system.status import (
    StatusActorSummary,
    StatusCollectionsSummary,
    StatusCollectionSummary,
    StatusDownloadTaskSummary,
    StatusImageSearchResource,
    StatusInsightsResource,
    StatusMediaFileSummary,
    StatusMediaLibrarySummary,
    StatusMediaLibraryUsage,
    StatusMovieSummary,
    StatusResource,
    StatusThumbnailSummary,
    StatusWatchTrendRange,
    StatusWatchTrendResource,
)
from src.service.catalog.actor_service import FEMALE_GENDER
from src.service.discovery import image_search_index_service
from src.service.playback import (
    media_library_service,
    media_read_service,
    media_thumbnail_service,
)

BACKEND_VERSION_ENV_KEY = "SAKURAMEDIA_BACKEND_VERSION"
BACKEND_VERSION_DEFAULT = "dev-local"
# 下载任务六分类字段名，作为分桶结果的唯一真相源。
DOWNLOAD_TASK_BUCKETS = (
    "downloading",
    "importing",
    "imported",
    "import_failed",
    "skipped",
    "download_failed",
)


def resolve_backend_version() -> str:
    return os.getenv(BACKEND_VERSION_ENV_KEY) or BACKEND_VERSION_DEFAULT


def _download_task_bucket(state: str, import_status: str) -> str:
    """把 state × import_status 折叠成用户视角分类；未知值向非终态桶靠以防漏计。"""
    if state == "completed":
        if import_status == IMPORT_STATUS_COMPLETED:
            return "imported"
        if import_status == IMPORT_STATUS_SKIPPED:
            return "skipped"
        if import_status in UNFINISHED_IMPORT_STATUSES:
            return "importing"
        return "import_failed"
    if state == "failed":
        return "download_failed"
    return "downloading"


def count_download_task_buckets() -> dict[str, int]:
    rows = (
        DownloadTask.select(
            DownloadTask.state, DownloadTask.import_status, fn.COUNT(DownloadTask.id)
        )
        .group_by(DownloadTask.state, DownloadTask.import_status)
        .tuples()
    )
    counts = {bucket: 0 for bucket in DOWNLOAD_TASK_BUCKETS}
    for state, import_status, total in rows:
        counts[_download_task_bucket(state, import_status)] += int(total or 0)
    return counts


def _download_task_summary() -> StatusDownloadTaskSummary:
    counts = count_download_task_buckets()
    return StatusDownloadTaskSummary(total=sum(counts.values()), **counts)


def _media_library_usages() -> list[StatusMediaLibraryUsage]:
    usage_rows = (
        Media.select(
            Media.library,
            fn.COUNT(Media.id),
            fn.COALESCE(fn.SUM(Media.file_size_bytes), 0),
        )
        .group_by(Media.library)
        .tuples()
    )
    usage_by_library_id = {
        int(library_id): (int(file_count or 0), int(total_size_bytes or 0))
        for library_id, file_count, total_size_bytes in usage_rows
    }
    # 以媒体库表为基准，保证没有媒体的空库也出现在结果里。
    space_by_library_id = media_library_service.storage_space_usages()
    usages = []
    for library in MediaLibrary.select().order_by(MediaLibrary.id.asc()):
        file_count, total_size_bytes = usage_by_library_id.get(library.id, (0, 0))
        space = space_by_library_id.get(library.id)
        usages.append(
            StatusMediaLibraryUsage(
                library_id=library.id,
                name=library.name,
                provider_key=library.provider_key,
                file_count=file_count,
                total_size_bytes=total_size_bytes,
                space_total_bytes=None if space is None else space.total_bytes,
                space_used_bytes=None if space is None else space.used_bytes,
                space_free_bytes=None if space is None else space.free_bytes,
            )
        )
    return usages


def _collection_summaries() -> StatusCollectionsSummary:
    system_playlist_kinds = tuple(SYSTEM_PLAYLIST_KINDS)
    return StatusCollectionsSummary(
        playlists=StatusCollectionSummary(
            count=Playlist.select()
            .where(Playlist.kind.not_in(system_playlist_kinds))
            .count(),
            item_count=(
                PlaylistMovie.select()
                .join(Playlist)
                .where(Playlist.kind.not_in(system_playlist_kinds))
                .count()
            ),
        ),
        video_collections=StatusCollectionSummary(
            count=VideoCollection.select().count(),
            item_count=VideoCollectionItem.select().count(),
        ),
        clip_collections=StatusCollectionSummary(
            count=ClipCollection.select().count(),
            item_count=ClipCollectionItem.select().count(),
        ),
        moment_collections=StatusCollectionSummary(
            count=MomentCollection.select().count(),
            item_count=MomentCollectionItem.select().count(),
        ),
    )


def get_status() -> StatusResource:
    female_total = (
        Actor.select()
        .where(Actor.gender == FEMALE_GENDER, Actor.merged_into.is_null())
        .count()
    )
    female_subscribed = (
        Actor.select()
        .where(
            (Actor.gender == FEMALE_GENDER)
            & (Actor.is_subscribed == True)
            & Actor.merged_into.is_null()
        )
        .count()
    )

    movie_total = Movie.select().count()
    movie_subscribed = Movie.select().where(Movie.is_subscribed == True).count()
    movie_playable = (
        Media.select(fn.COUNT(fn.DISTINCT(Media.movie)))
        .where(Media.valid == True)
        .scalar()
        or 0
    )

    media_file_total = Media.select().count()
    media_file_total_size_bytes = (
        Media.select(fn.COALESCE(fn.SUM(Media.file_size_bytes), 0)).scalar() or 0
    )

    media_library_total = MediaLibrary.select().count()
    thumbnail_counts = media_thumbnail_service.count_media_states()

    return StatusResource(
        backend_version=resolve_backend_version(),
        actors=StatusActorSummary(
            female_total=female_total,
            female_subscribed=female_subscribed,
        ),
        movies=StatusMovieSummary(
            total=movie_total,
            subscribed=movie_subscribed,
            playable=movie_playable,
        ),
        media_files=StatusMediaFileSummary(
            total=media_file_total,
            total_size_bytes=media_file_total_size_bytes,
        ),
        media_libraries=StatusMediaLibrarySummary(total=media_library_total),
        thumbnails=StatusThumbnailSummary(
            pending_media=thumbnail_counts.pending_media,
            retry_wait_media=thumbnail_counts.retry_wait_media,
            terminal_failed_media=thumbnail_counts.terminal_failed_media,
        ),
    )


def get_insights() -> StatusInsightsResource:
    return StatusInsightsResource(
        download_tasks=_download_task_summary(),
        media_libraries=_media_library_usages(),
        collections=_collection_summaries(),
    )


def get_watch_trend(range_value: StatusWatchTrendRange) -> StatusWatchTrendResource:
    return media_read_service.get_watch_trend(range_value)


def get_image_search_status() -> StatusImageSearchResource:
    return image_search_index_service.get_image_search_status()
