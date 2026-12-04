"""发现与推荐域公开导出（按需懒加载，避免包级循环导入）。"""

from importlib import import_module

_SUBMODULES = frozenset(
    {
        "daily_recommendation_service",
        "embedding_client",
        "hot_actress_release_service",
        "image_search_index_service",
        "image_search_service",
        "moment_recommendation_service",
        "qdrant_base",
        "qdrant_cover_image_store",
        "qdrant_movie_similarity_store",
        "qdrant_plot_image_store",
        "qdrant_thumbnail_store",
        "ranking_service",
        "recommendation_service",
        "roam_service",
        "taste_profile_service",
        "visual_appeal_scorer",
        "visual_appeal_sync_service",
    }
)

_LAZY_EXPORTS = {
    "EmbeddingClient": ".embedding_client",
    "EmbeddingClientError": ".embedding_client",
    "get_embedding_client": ".embedding_client",
    "IMAGE_SEARCH_INDEX_REBUILD_REQUIRED_ERROR_CODE": ".image_search_index_service",
    "INDEX_SPACE_STATE_READY": ".image_search_index_service",
    "INDEX_SPACE_STATE_REBUILD_REQUIRED": ".image_search_index_service",
    "INDEX_SPACE_STATE_UNAVAILABLE": ".image_search_index_service",
    "INDEX_SPACE_STATE_UNINITIALIZED": ".image_search_index_service",
    "ImageSearchIndexRebuildRequiredError": ".image_search_index_service",
    "ImageSearchIndexSpaceStatus": ".image_search_index_service",
    "ImageSearchService": ".image_search_service",
    "get_image_search_service": ".image_search_service",
    "get_movie_cover_image_search_service": ".image_search_service",
    "get_movie_plot_image_search_service": ".image_search_service",
    "normalize_image_search_query": ".image_search_service",
    "CoverImageVectorRecord": ".qdrant_cover_image_store",
    "CoverImageVectorSearchHit": ".qdrant_cover_image_store",
    "QdrantCoverImageStore": ".qdrant_cover_image_store",
    "get_qdrant_cover_image_store": ".qdrant_cover_image_store",
    "PlotImageVectorRecord": ".qdrant_plot_image_store",
    "PlotImageVectorSearchHit": ".qdrant_plot_image_store",
    "QdrantPlotImageStore": ".qdrant_plot_image_store",
    "get_qdrant_plot_image_store": ".qdrant_plot_image_store",
    "QdrantThumbnailStore": ".qdrant_thumbnail_store",
    "ThumbnailVectorRecord": ".qdrant_thumbnail_store",
    "ThumbnailVectorSearchHit": ".qdrant_thumbnail_store",
    "get_qdrant_thumbnail_store": ".qdrant_thumbnail_store",
}

__all__ = [
    "IMAGE_SEARCH_INDEX_REBUILD_REQUIRED_ERROR_CODE",
    "INDEX_SPACE_STATE_READY",
    "INDEX_SPACE_STATE_REBUILD_REQUIRED",
    "INDEX_SPACE_STATE_UNAVAILABLE",
    "INDEX_SPACE_STATE_UNINITIALIZED",
    "CoverImageVectorRecord",
    "CoverImageVectorSearchHit",
    "EmbeddingClient",
    "EmbeddingClientError",
    "ImageSearchIndexRebuildRequiredError",
    "ImageSearchIndexSpaceStatus",
    "ImageSearchService",
    "PlotImageVectorRecord",
    "PlotImageVectorSearchHit",
    "QdrantCoverImageStore",
    "QdrantPlotImageStore",
    "QdrantThumbnailStore",
    "ThumbnailVectorRecord",
    "ThumbnailVectorSearchHit",
    "daily_recommendation_service",
    "get_embedding_client",
    "get_image_search_service",
    "get_movie_cover_image_search_service",
    "get_movie_plot_image_search_service",
    "get_qdrant_cover_image_store",
    "get_qdrant_plot_image_store",
    "get_qdrant_thumbnail_store",
    "hot_actress_release_service",
    "image_search_index_service",
    "image_search_service",
    "moment_recommendation_service",
    "normalize_image_search_query",
    "ranking_service",
    "recommendation_service",
    "roam_service",
    "taste_profile_service",
    "visual_appeal_scorer",
    "visual_appeal_sync_service",
]


def __getattr__(name: str):
    if name in _SUBMODULES:
        module = import_module(f".{name}", __name__)
        globals()[name] = module
        return module
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
