
from fastapi import APIRouter, Body, Depends, Query, Response, status

from src.api.routers._utils import (
    parse_csv_positive_ints,
    parse_optional_exact_text,
    sse_streaming_response,
    to_sse_event,
)
from src.api.routers.deps import db_deps, get_current_user
from src.schema.catalog.movies import (
    MovieBlacklistBatchRequest,
    MovieCollectionMarkRequest,
    MovieCollectionMarkResponse,
    MovieCollectionPrefixAddResource,
    MovieCollectionPrefixPreviewResource,
    MovieCollectionPrefixRequest,
    MovieCollectionRuleSettingsResource,
    MovieCollectionRuleSettingsUpdateRequest,
    MovieCollectionRuleSettingsUpdateResponse,
    MovieCollectionStatusResource,
    MovieCollectionType,
    MovieDetailResource,
    MovieInteractionFilterOptionsResource,
    MovieListItemResource,
    MovieListItemWithRatingResource,
    MovieListStatus,
    MovieMakerOptionResource,
    MovieManualScrapeApplyRequest,
    MovieManualScrapePreviewRequest,
    MovieManualScrapePreviewResource,
    MovieManualScrapeSourceResource,
    MovieMergedPlaybackResource,
    MovieMetadataImportRequest,
    MovieNumberParseRequest,
    MovieNumberParseResponse,
    MovieNumberSource,
    MovieReviewResource,
    MovieReviewSort,
    MovieSeriesListRequest,
    MovieSeriesOptionResource,
    MovieSubscriptionBatchRequest,
    MovieSubscriptionBatchResponse,
    MovieSubtitleStatus,
    MovieWatchStateRequest,
    MovieWatchStateResource,
    MovieWatchStatus,
    SimilarMovieListItemResource,
    TagMatchMode,
)
from src.schema.catalog.subtitles import MovieSubtitleListResource
from src.schema.common.pagination import PageResponse
from src.schema.system.movie_translation import (
    MovieTranslateRequest,
    MovieTranslateResultResource,
)
from src.service.catalog import (
    MovieListFilter,
    movie_collection_rule_service,
    movie_manual_scrape_service,
    movie_metadata_service,
    movie_query_service,
    movie_service,
    movie_subscription_service,
    movie_subtitle_service,
)
from src.service.discovery import recommendation_service

router = APIRouter(
    prefix="/movies",
    tags=["movies"],
    dependencies=[Depends(db_deps), Depends(get_current_user)],
)


@router.get("", response_model=PageResponse[MovieListItemWithRatingResource])
def list_movies(
    actor_id: int | None = None,
    actor_age_min: int | None = Query(default=None, ge=0),
    actor_age_max: int | None = Query(default=None, ge=0),
    tag_ids: str | None = Query(default=None),
    tag_match: TagMatchMode = Query(default=TagMatchMode.OR),
    media_tag_ids: str | None = Query(default=None),
    media_tag_match: TagMatchMode = Query(default=TagMatchMode.OR),
    year: str | None = Query(default=None),
    status: MovieListStatus = MovieListStatus.ALL,
    watch_status: MovieWatchStatus = MovieWatchStatus.ALL,
    subtitle_status: MovieSubtitleStatus = MovieSubtitleStatus.ALL,
    collection_type: MovieCollectionType = MovieCollectionType.ALL,
    number_source: MovieNumberSource = MovieNumberSource.ALL,
    sort: str | None = Query(default=None),
    director_name: str | None = Query(default=None),
    maker_name: str | None = Query(default=None),
    heat_min: int | None = Query(default=None, ge=0),
    heat_max: int | None = Query(default=None, ge=0),
    resolution: str | None = Query(default=None),
    blacklisted: bool = False,
    include_blacklisted: bool = False,
    query: str | None = Query(default=None),
    rated: bool = Query(default=False),
    library_id: int | None = Query(default=None, ge=1),
    page: int = 1,
    page_size: int = 20,
):
    filters = MovieListFilter(
        actor_id=actor_id,
        actor_age_min=actor_age_min,
        actor_age_max=actor_age_max,
        tag_ids=parse_csv_positive_ints(tag_ids, "tag_ids", error_code="invalid_movie_filter"),
        tag_match=tag_match,
        media_tag_ids=parse_csv_positive_ints(
            media_tag_ids, "media_tag_ids", error_code="invalid_movie_filter"
        ),
        media_tag_match=media_tag_match,
        years=parse_csv_positive_ints(year, "year", error_code="invalid_movie_filter"),
        status=status,
        watch_status=watch_status,
        subtitle_status=subtitle_status,
        collection_type=collection_type,
        number_source=number_source,
        director_name=parse_optional_exact_text(
            director_name, "director_name", error_code="invalid_movie_filter"
        ),
        maker_name=parse_optional_exact_text(
            maker_name, "maker_name", error_code="invalid_movie_filter"
        ),
        heat_min=heat_min,
        heat_max=heat_max,
        resolution=resolution,
        blacklisted=blacklisted,
        include_blacklisted=include_blacklisted,
        rated=rated,
        library_id=library_id,
    )
    return movie_query_service.list_movies(
        filters,
        sort=sort,
        query=query,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/interaction-filter-options",
    response_model=MovieInteractionFilterOptionsResource,
)
def get_movie_interaction_filter_options():
    return movie_query_service.get_interaction_filter_options()


@router.get("/makers", response_model=list[MovieMakerOptionResource])
def list_movie_makers(
    query: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
):
    return movie_query_service.list_movie_makers(
        query=parse_optional_exact_text(
            query, "query", error_code="invalid_movie_filter"
        ),
        limit=limit,
    )


@router.get("/series", response_model=list[MovieSeriesOptionResource])
def list_movie_series(
    query: str | None = Query(default=None),
    ids: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
):
    return movie_query_service.list_movie_series(
        query=parse_optional_exact_text(
            query, "query", error_code="invalid_movie_filter"
        ),
        series_ids=parse_csv_positive_ints(
            ids, "ids", error_code="invalid_movie_filter"
        ),
        limit=limit,
    )


@router.get("/latest", response_model=PageResponse[MovieListItemResource])
def list_latest_movies(page: int = 1, page_size: int = 20):
    return movie_query_service.list_latest_movies(page=page, page_size=page_size)


@router.post("/by-series", response_model=PageResponse[MovieListItemResource])
def list_movies_by_series(payload: MovieSeriesListRequest):
    return movie_query_service.list_movies_by_series(
        series_id=payload.series_id,
        sort=payload.sort,
        page=payload.page,
        page_size=payload.page_size,
    )


@router.get("/subscribed-actors/latest", response_model=PageResponse[MovieListItemResource])
def list_subscribed_actor_latest_movies(page: int = 1, page_size: int = 20):
    return movie_query_service.list_subscribed_actor_latest_movies(
        page=page, page_size=page_size
    )


@router.post("/search/parse-number", response_model=MovieNumberParseResponse)
def parse_movie_number(payload: MovieNumberParseRequest):
    return movie_query_service.parse_movie_number_query(payload.query)


@router.get("/{movie_number}/collection-status", response_model=MovieCollectionStatusResource)
def get_movie_collection_status(movie_number: str):
    return movie_service.get_movie_collection_status(movie_number)


@router.put("/{movie_number}/watch-state", response_model=MovieWatchStateResource)
def set_movie_watch_state(movie_number: str, payload: MovieWatchStateRequest):
    return movie_service.set_watch_state(movie_number, payload.state)


@router.patch("/collection-type", response_model=MovieCollectionMarkResponse)
def mark_movie_collection_type(payload: MovieCollectionMarkRequest):
    return movie_service.mark_movie_collection_type(
        movie_numbers=payload.movie_numbers,
        collection_type=payload.collection_type,
    )


@router.get("/collection-rules", response_model=MovieCollectionRuleSettingsResource)
def get_movie_collection_rules():
    return movie_collection_rule_service.get_settings_resource()


@router.put(
    "/collection-rules", response_model=MovieCollectionRuleSettingsUpdateResponse
)
def update_movie_collection_rules(payload: MovieCollectionRuleSettingsUpdateRequest):
    return movie_collection_rule_service.update_settings(payload)


@router.post("/collection-rules/prefixes/preview", response_model=MovieCollectionPrefixPreviewResource)
def preview_movie_collection_prefix(payload: MovieCollectionPrefixRequest):
    return movie_collection_rule_service.preview_prefix(payload.prefix)


@router.post("/collection-rules/prefixes", response_model=MovieCollectionPrefixAddResource)
def add_movie_collection_prefix(payload: MovieCollectionPrefixRequest):
    return movie_collection_rule_service.add_prefix(payload.prefix)


@router.post("/subscriptions", response_model=MovieSubscriptionBatchResponse)
def batch_subscribe_movies(payload: MovieSubscriptionBatchRequest):
    return movie_subscription_service.batch_set_subscription(payload.movie_numbers)


@router.post("/unsubscriptions", response_model=MovieSubscriptionBatchResponse)
def batch_unsubscribe_movies(payload: MovieSubscriptionBatchRequest):
    return movie_subscription_service.batch_unsubscribe_movies(payload.movie_numbers)


@router.put("/blacklist", status_code=status.HTTP_204_NO_CONTENT)
def blacklist_movies(payload: MovieBlacklistBatchRequest):
    movie_service.set_blacklisted(payload, blacklisted=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/blacklist", status_code=status.HTTP_204_NO_CONTENT)
def unblacklist_movies(payload: MovieBlacklistBatchRequest):
    movie_service.set_blacklisted(payload, blacklisted=False)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{movie_number}/reviews", response_model=list[MovieReviewResource])
def get_movie_reviews(
    movie_number: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1),
    sort: MovieReviewSort = MovieReviewSort.RECENTLY,
):
    return movie_service.get_movie_reviews(
        movie_number=movie_number,
        page=page,
        page_size=page_size,
        sort=sort,
    )


@router.get("/{movie_number}/subtitles", response_model=MovieSubtitleListResource)
def get_movie_subtitles(movie_number: str):
    return movie_subtitle_service.get_movie_subtitles(movie_number)


@router.delete(
    "/{movie_number}/subtitles/{subtitle_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_movie_subtitle(movie_number: str, subtitle_id: int):
    movie_subtitle_service.delete_movie_subtitle(movie_number, subtitle_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{movie_number}/similar", response_model=list[SimilarMovieListItemResource])
def list_similar_movies(
    movie_number: str,
    limit: int = Query(default=20, ge=0, le=100),
):
    return recommendation_service.list_similar_resources(
        movie_number=movie_number,
        limit=limit,
    )


@router.post("/metadata-imports")
def create_movie_metadata_import(payload: MovieMetadataImportRequest):
    def stream():
        for event, event_payload in (
            movie_metadata_service.stream_search_and_upsert_movie(
                payload.movie_number
            )
        ):
            yield to_sse_event(event, event_payload)

    return sse_streaming_response(stream())


@router.post(
    "/{movie_number}/metadata-refresh",
    response_model=MovieDetailResource,
)
def refresh_movie_metadata(movie_number: str):
    return movie_metadata_service.refresh_movie_metadata(movie_number)


@router.get(
    "/{movie_number}/manual-scrape/sources",
    response_model=list[MovieManualScrapeSourceResource],
)
def list_movie_manual_scrape_sources(movie_number: str):
    return movie_manual_scrape_service.list_manual_scrape_sources(movie_number)


@router.post(
    "/{movie_number}/manual-scrape/preview",
    response_model=MovieManualScrapePreviewResource,
)
def preview_movie_manual_scrape(
    movie_number: str,
    payload: MovieManualScrapePreviewRequest,
):
    return movie_manual_scrape_service.preview_manual_scrape(
        movie_number,
        payload.plugin_id,
        query_movie_number=payload.query_movie_number,
    )


@router.post(
    "/{movie_number}/manual-scrape/apply",
    response_model=MovieDetailResource,
)
def apply_movie_manual_scrape(
    movie_number: str,
    payload: MovieManualScrapeApplyRequest,
):
    return movie_manual_scrape_service.apply_manual_scrape(
        movie_number,
        preview_id=payload.preview_id,
        fields=payload.fields,
    )


@router.delete(
    "/{movie_number}/manual-scrape/previews/{preview_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def discard_movie_manual_scrape_preview(movie_number: str, preview_id: str):
    movie_manual_scrape_service.discard_manual_scrape_preview(
        movie_number, preview_id
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{movie_number}/translate",
    response_model=MovieTranslateResultResource,
)
def translate_movie_text(
    movie_number: str,
    payload: MovieTranslateRequest | None = Body(default=None),
):
    from src.service.catalog import movie_translation_service

    parsed = payload or MovieTranslateRequest()
    return movie_translation_service.translate_single_movie(
        movie_number,
        force=parsed.force,
        backfill_summary=parsed.backfill_summary,
    )


@router.put(
    "/{movie_number}/actors/{actor_id}", status_code=status.HTTP_204_NO_CONTENT
)
def add_movie_actor(movie_number: str, actor_id: int):
    """幂等加入演员；首次编辑后影片演员表转为人工管理。"""
    movie_service.add_movie_actor(movie_number, actor_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/{movie_number}/actors/{actor_id}", status_code=status.HTTP_204_NO_CONTENT
)
def remove_movie_actor(movie_number: str, actor_id: int):
    """幂等移除演员；首次编辑后影片演员表转为人工管理。"""
    movie_service.remove_movie_actor(movie_number, actor_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{movie_number}/actors/reset", status_code=status.HTTP_204_NO_CONTENT
)
def reset_movie_actor_ownership(movie_number: str):
    """恢复演员表自动管理；下一次元数据刷新会重新同步远端演员。"""
    movie_service.reset_movie_actor_ownership(movie_number)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{movie_number}/merged-playback", response_model=MovieMergedPlaybackResource)
def get_merged_playback(
    movie_number: str,
    library_id: int = Query(..., ge=1),
    media_ids: str | None = Query(default=None),
):
    return movie_service.get_merged_playback(
        movie_number,
        library_id,
        media_ids=parse_csv_positive_ints(
            media_ids,
            "media_ids",
            error_code="invalid_merged_playback",
        ),
    )


@router.get("/{movie_number}", response_model=MovieDetailResource)
def get_movie_detail(movie_number: str):
    return movie_service.get_movie_detail(movie_number)


@router.put("/{movie_number}/subscription", status_code=status.HTTP_204_NO_CONTENT)
def subscribe_movie(movie_number: str):
    movie_subscription_service.set_subscription(movie_number, True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{movie_number}/subscription", status_code=status.HTTP_204_NO_CONTENT)
def unsubscribe_movie(movie_number: str):
    movie_subscription_service.unsubscribe_movie(movie_number)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
