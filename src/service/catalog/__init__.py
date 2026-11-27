"""目录域公开导出（按需懒加载，避免包级循环导入）。"""

from importlib import import_module

_LAZY_EXPORTS = {
    "ActorMergeService": ".actor_merge_service",
    "ActorOwnershipGateway": ".ownership_gateway",
    "ActorResolutionService": ".actor_resolution_service",
    "ActorService": ".actor_service",
    "ActorSubscriptionSyncParams": ".subscribed_actor_movie_sync_service",
    "CatalogImportService": ".movie_metadata_service",
    "ImageDownloadError": ".movie_image_service",
    "MetadataSourceService": ".plugin_sources",
    "MovieActorService": ".movie_service",
    "MovieImageService": ".movie_image_service",
    "MovieImageWriteService": ".movie_image_service",
    "MovieListFilter": ".movie_query_service",
    "MovieMetadataImportService": ".movie_metadata_service",
    "MovieMetadataRefreshService": ".movie_metadata_service",
    "MovieOwnershipGateway": ".ownership_gateway",
    "MovieQueryService": ".movie_query_service",
    "MovieReviewSourceService": ".plugin_sources",
    "MovieService": ".movie_service",
    "MovieStatsService": ".movie_stats_sync_service",
    "MovieStatsSourceService": ".plugin_sources",
    "MovieStatsSyncService": ".movie_stats_sync_service",
    "MovieSubscriptionSearchStateService": ".movie_subscription_service",
    "MovieSubscriptionService": ".movie_subscription_service",
    "MovieSubtitleService": ".movie_subtitle_service",
    "MovieThinCoverBackfillService": ".movie_image_service",
    "MovieWatchService": ".movie_service",
    "RatingService": ".rating_service",
    "SubscribedActorMovieSyncService": ".subscribed_actor_movie_sync_service",
    "TagNameNormalizeService": ".tag_service",
    "TagService": ".tag_service",
    "ViewHistoryService": ".view_history_service",
}

__all__ = [
    "ActorMergeService",
    "ActorOwnershipGateway",
    "ActorResolutionService",
    "ActorService",
    "ActorSubscriptionSyncParams",
    "CatalogImportService",
    "ImageDownloadError",
    "MetadataSourceService",
    "MovieActorService",
    "MovieImageService",
    "MovieImageWriteService",
    "MovieListFilter",
    "MovieMetadataImportService",
    "MovieMetadataRefreshService",
    "MovieOwnershipGateway",
    "MovieQueryService",
    "MovieReviewSourceService",
    "MovieService",
    "MovieStatsService",
    "MovieStatsSourceService",
    "MovieStatsSyncService",
    "MovieSubscriptionSearchStateService",
    "MovieSubscriptionService",
    "MovieSubtitleService",
    "MovieThinCoverBackfillService",
    "MovieWatchService",
    "RatingService",
    "SubscribedActorMovieSyncService",
    "TagNameNormalizeService",
    "TagService",
    "ViewHistoryService",
]


def __getattr__(name: str):
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
