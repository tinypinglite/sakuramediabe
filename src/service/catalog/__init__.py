"""目录域公开导出（按需懒加载，避免包级循环导入）。"""

from importlib import import_module

_LAZY_EXPORTS = {
    "ActorLookupIndex": ".actor_resolution_service",
    "ActorSubscriptionSyncParams": ".subscribed_actor_movie_sync_service",
    "CatalogImportService": ".movie_metadata_service",
    "ImageDownloadError": ".movie_image_service",
    "MetadataSourceService": ".plugin_sources",
    "MovieImageService": ".movie_image_service",
    "MovieListFilter": ".movie_query_service",
    "MovieReviewSourceService": ".plugin_sources",
    "MovieStatsSourceService": ".plugin_sources",
}

__all__ = [
    "ActorLookupIndex",
    "ActorSubscriptionSyncParams",
    "CatalogImportService",
    "ImageDownloadError",
    "MetadataSourceService",
    "MovieImageService",
    "MovieListFilter",
    "MovieReviewSourceService",
    "MovieStatsSourceService",
]


def __getattr__(name: str):
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
