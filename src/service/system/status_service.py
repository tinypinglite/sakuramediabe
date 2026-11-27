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
from src.service.discovery.image_search_index_service import ImageSearchIndexService
from src.service.playback.media_library_service import MediaLibraryService
from src.service.playback.media_read_service import WatchTrendService
from src.service.playback.media_thumbnail_service import MediaThumbnailService


class StatusService:
    FEMALE_GENDER = 1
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

    @classmethod
    def get_status(cls) -> StatusResource:
        female_total = (
            Actor.select()
            .where(Actor.gender == cls.FEMALE_GENDER, Actor.merged_into.is_null())
            .count()
        )
        female_subscribed = (
            Actor.select()
            .where(
                (Actor.gender == cls.FEMALE_GENDER)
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
        thumbnail_counts = MediaThumbnailService.count_media_states()

        return StatusResource(
            backend_version=cls._resolve_backend_version(),
            actors=StatusActorSummary(
                female_total=int(female_total),
                female_subscribed=int(female_subscribed),
            ),
            movies=StatusMovieSummary(
                total=int(movie_total),
                subscribed=int(movie_subscribed),
                playable=int(movie_playable),
            ),
            media_files=StatusMediaFileSummary(
                total=int(media_file_total),
                total_size_bytes=int(media_file_total_size_bytes),
            ),
            media_libraries=StatusMediaLibrarySummary(total=int(media_library_total)),
            thumbnails=StatusThumbnailSummary(
                pending_media=thumbnail_counts.pending_media,
                retry_wait_media=thumbnail_counts.retry_wait_media,
                terminal_failed_media=thumbnail_counts.terminal_failed_media,
            ),
        )

    @classmethod
    def get_insights(cls) -> StatusInsightsResource:
        return StatusInsightsResource(
            download_tasks=cls._download_task_summary(),
            media_libraries=cls._media_library_usages(),
            collections=cls._collection_summaries(),
        )

    @staticmethod
    def get_watch_trend(range_value: StatusWatchTrendRange) -> StatusWatchTrendResource:
        return WatchTrendService.get_watch_trend(range_value)

    @staticmethod
    def get_image_search_status() -> StatusImageSearchResource:
        return ImageSearchIndexService.get_status()

    @classmethod
    def _download_task_summary(cls) -> StatusDownloadTaskSummary:
        rows = (
            DownloadTask.select(
                DownloadTask.state, DownloadTask.import_status, fn.COUNT(DownloadTask.id)
            )
            .group_by(DownloadTask.state, DownloadTask.import_status)
            .tuples()
        )
        counts = {bucket: 0 for bucket in cls.DOWNLOAD_TASK_BUCKETS}
        for state, import_status, total in rows:
            counts[cls._download_task_bucket(state, import_status)] += int(total or 0)
        return StatusDownloadTaskSummary(total=sum(counts.values()), **counts)

    @staticmethod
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

    @staticmethod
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
        space_by_library_id = MediaLibraryService.storage_space_usages()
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

    @staticmethod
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

    @classmethod
    def _resolve_backend_version(cls) -> str:
        backend_version = os.getenv(cls.BACKEND_VERSION_ENV_KEY)
        return backend_version or cls.BACKEND_VERSION_DEFAULT
