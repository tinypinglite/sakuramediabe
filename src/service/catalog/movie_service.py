"""影片详情拼装、人工写操作、演员表编辑与观看状态标记。

列表/筛选/计数只读查询见 ``movie_query_service``；订阅状态与批量订阅见
``movie_subscription_service``；元数据导入与刷新见 ``movie_metadata_service``。
"""

from __future__ import annotations

from peewee import JOIN, fn

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.model import (
    PLAYLIST_KIND_FAVORITES,
    Actor,
    Image,
    Media,
    MediaProgress,
    Movie,
    MovieActor,
    MoviePlotImage,
    MovieTag,
    Tag,
    get_database,
)
from src.model.catalog.movies import MOVIE_ACTOR_LIST_FIELD
from src.plugins.extensions.reviews import PluginMovieReview
from src.schema.catalog.actors import ImageResource
from src.schema.catalog.movies import (
    MovieActorResource,
    MovieBlacklistBatchRequest,
    MovieCollectionMarkResponse,
    MovieCollectionMarkType,
    MovieCollectionStatusResource,
    MovieDetailResource,
    MovieMergedPlaybackResource,
    MovieReviewSort,
    MovieWatchStateResource,
    TagResource,
)
from src.service.catalog.movie_query_service import (
    dedup_movie_number_keys,
)
from src.service.catalog.ownership_gateway import (
    MANUAL_MOVIE_FIELD_OWNER,
    release_movie_actor_list_ownership,
    take_movie_actor_list_ownership,
    update_movie_host_manual,
)
from src.service.catalog.plugin_sources import (
    MovieReviewSourceService,
    MovieReviewsUnavailable,
)
from src.service.helpers import (
    find_movie_by_number,
    require_record,
    with_movie_card_relations,
)
from src.service.playback import media_playback_service
from src.service.playback.media_read_service import (
    list_media_detail_items,
    list_movie_points,
)


def _require_movie(movie_number: str) -> Movie:
    return require_record(
        Movie,
        Movie.movie_number == movie_number,
        error_code="movie_not_found",
        error_message="影片不存在",
        error_details={"movie_number": movie_number},
    )


def require_movie_by_normalized_number(movie_number: str) -> tuple[Movie, str]:
    movie = find_movie_by_number(movie_number)
    if movie is None:
        raise ApiError(
            404, "movie_not_found", "影片不存在", {"movie_number": movie_number}
        )
    return movie, movie.movie_number


def _movie_actors(movie: Movie) -> list[MovieActorResource]:
    profile_image_override = Image.alias()
    actors = list(
        Actor.select(Actor, Image, profile_image_override)
        .join(Image, JOIN.LEFT_OUTER, on=(Actor.profile_image == Image.id))
        .switch(Actor)
        .join(
            profile_image_override,
            JOIN.LEFT_OUTER,
            on=(Actor.profile_image_override == profile_image_override.id),
            attr="profile_image_override",
        )
        .switch(Actor)
        .join(MovieActor, JOIN.INNER, on=(MovieActor.actor == Actor.id))
        .where(MovieActor.movie == movie)
        .order_by(Actor.id)
    )
    return [
        MovieActorResource(
            id=actor.id,
            name=actor.name,
            alias_name=actor.alias_name,
            display_name=actor.display_name,
            gender=actor.gender,
            is_subscribed=actor.is_subscribed,
            profile_image=(
                ImageResource.from_attributes_model(actor.effective_profile_image)
                if actor.effective_profile_image is not None
                else None
            ),
        )
        for actor in actors
    ]


def _plot_images(movie: Movie) -> list[Image]:
    query = (
        MoviePlotImage.select(MoviePlotImage, Image)
        .join(Image)
        .where(MoviePlotImage.movie == movie)
        .order_by(MoviePlotImage.id)
    )
    return [link.image for link in query]


def get_merged_playback(
    movie_number: str,
    library_id: int,
    *,
    media_ids: list[int] | None = None,
) -> MovieMergedPlaybackResource:
    return media_playback_service.get_merged_playback(
        _require_movie(movie_number), library_id, media_ids=media_ids
    )


def get_movie_detail(movie_number: str) -> MovieDetailResource:
    query, _thin_cover_alias = with_movie_card_relations(Movie.select(Movie))
    movie = query.where(Movie.movie_number == movie_number).get_or_none()
    if movie is None:
        raise ApiError(
            404, "movie_not_found", "影片不存在", {"movie_number": movie_number}
        )

    tags = [
        TagResource(tag_id=tag.id, name=tag.name)
        for tag in Tag.select(Tag)
        .join(MovieTag)
        .where(MovieTag.movie == movie)
        .order_by(Tag.id)
    ]

    movie.actors = _movie_actors(movie)
    movie.is_actors_manually_managed = (
        (movie.field_owners or {}).get(MOVIE_ACTOR_LIST_FIELD)
        == MANUAL_MOVIE_FIELD_OWNER
    )
    movie.tags = tags
    movie.plot_images = _plot_images(movie)
    movie.media_items = list_media_detail_items(movie=movie, include_tags=True)
    movie.media_count = len(movie.media_items)
    movie.points = list_movie_points(movie.movie_number, movie.media_items)
    movie.merge_playback_candidates = (
        media_playback_service.merge_playback_candidates(movie)
    )
    # collections / discovery 上层服务依赖 catalog，仅在详情聚合处延迟导入以打破循环。
    from src.service.collections import playlist_service
    from src.service.discovery import ranking_service

    movie.playlists = playlist_service.list_movie_playlists(movie)
    movie.favorite_playlist_id = playlist_service.get_system_playlist_id(
        PLAYLIST_KIND_FAVORITES
    )
    movie.rankings = ranking_service.list_movie_rankings(movie.id)
    movie.can_play = any(media_item.valid for media_item in movie.media_items)
    return MovieDetailResource.from_attributes_model(movie)


def get_movie_collection_status(movie_number: str) -> MovieCollectionStatusResource:
    movie, _ = require_movie_by_normalized_number(movie_number)
    return MovieCollectionStatusResource(
        movie_number=movie.movie_number,
        is_collection=bool(movie.is_collection),
    )


def mark_movie_collection_type(
    movie_numbers: list[str],
    collection_type: MovieCollectionMarkType,
) -> MovieCollectionMarkResponse:
    requested_count = len(movie_numbers)
    movie_number_keys, _ = dedup_movie_number_keys(movie_numbers)
    if not movie_number_keys:
        return MovieCollectionMarkResponse(
            requested_count=requested_count, updated_count=0
        )
    matched_movie_ids = [
        movie.id
        for movie in Movie.select(Movie.id).where(
            fn.UPPER(Movie.movie_number).in_(movie_number_keys)
        )
    ]
    if not matched_movie_ids:
        return MovieCollectionMarkResponse(
            requested_count=requested_count, updated_count=0
        )
    updated_count = update_movie_host_manual(
        matched_movie_ids,
        {"is_collection": collection_type == MovieCollectionMarkType.COLLECTION},
    )
    return MovieCollectionMarkResponse(
        requested_count=requested_count, updated_count=updated_count
    )


def get_movie_reviews(
    movie_number: str,
    page: int = 1,
    page_size: int = 20,
    sort: MovieReviewSort = MovieReviewSort.RECENTLY,
) -> list[PluginMovieReview]:
    _require_movie(movie_number)
    try:
        return MovieReviewSourceService.fetch(
            movie_number, page=page, page_size=page_size, sort=sort.value
        )
    except MovieReviewsUnavailable as exc:
        raise ApiError(
            502,
            "movie_review_fetch_failed",
            "影片评论拉取失败",
            {"movie_number": movie_number, "detail": str(exc)},
        ) from exc


def set_blacklisted(payload: MovieBlacklistBatchRequest, *, blacklisted: bool) -> None:
    ordered_keys, display_by_key = dedup_movie_number_keys(payload.movie_numbers)
    with get_database().atomic():
        movies = list(
            Movie.select()
            .where(fn.UPPER(Movie.movie_number).in_(ordered_keys))
            .order_by(Movie.id)
            .for_update()
        )
        matched_keys = {movie.movie_number.strip().upper() for movie in movies}
        missing = [
            display_by_key[key] for key in ordered_keys if key not in matched_keys
        ]
        if missing:
            raise ApiError(
                404, "movie_not_found", "影片不存在", {"movie_numbers": missing}
            )
        if blacklisted:
            subscribed = [movie.movie_number for movie in movies if movie.is_subscribed]
            if subscribed:
                raise ApiError(
                    409,
                    "movie_is_subscribed",
                    "已订阅影片不能加入黑名单，请先取消订阅",
                    {"movie_numbers": subscribed},
                )
        update_movie_host_manual(
            [movie.id for movie in movies], {"is_blacklisted": blacklisted}
        )


def _locked_movie(movie_number: str) -> Movie:
    movie, _ = require_movie_by_normalized_number(movie_number)
    locked = (
        Movie.select().where(Movie.id == movie.id).for_update().get_or_none()
    )
    if locked is None:
        raise ApiError(
            404, "movie_not_found", "影片不存在", {"movie_number": movie_number}
        )
    return locked


def _locked_canonical_actor(actor_id: int) -> Actor:
    seen_ids: set[int] = set()
    candidate_id = actor_id
    while candidate_id not in seen_ids:
        seen_ids.add(candidate_id)
        canonical = Actor.resolve_canonical(candidate_id)
        if canonical is None:
            break
        actor = (
            Actor.select()
            .where(Actor.id == canonical.id)
            .for_update()
            .get_or_none()
        )
        if actor is None:
            break
        if actor.merged_into_id is None:
            return actor
        candidate_id = actor.merged_into_id
    raise ApiError(404, "actor_not_found", "演员不存在", {"actor_id": actor_id})


def add_movie_actor(movie_number: str, actor_id: int) -> None:
    """影片演员表加入演员，同时将演员列表设为人工接管。"""
    with get_database().atomic():
        movie = _locked_movie(movie_number)
        actor = _locked_canonical_actor(actor_id)
        MovieActor.get_or_create(movie=movie, actor=actor)
        take_movie_actor_list_ownership(movie.id)


def remove_movie_actor(movie_number: str, actor_id: int) -> None:
    """影片演员表移除演员，同时将演员列表设为人工接管。"""
    with get_database().atomic():
        movie = _locked_movie(movie_number)
        actor = _locked_canonical_actor(actor_id)
        MovieActor.delete().where(
            MovieActor.movie == movie, MovieActor.actor == actor
        ).execute()
        take_movie_actor_list_ownership(movie.id)


def reset_movie_actor_ownership(movie_number: str) -> None:
    """解除影片演员表的人工接管，恢复自动刷新。"""
    with get_database().atomic():
        movie = _locked_movie(movie_number)
        release_movie_actor_list_ownership(movie.id)


def set_watch_state(movie_number: str, state: str) -> MovieWatchStateResource:
    """手动标记影片已看/未看。"""
    movie = _require_movie(movie_number)
    media_items = list(Media.select().where(Media.movie == movie.movie_number))
    if not media_items:
        raise ApiError(
            409,
            "movie_has_no_media",
            "影片没有媒体，无法标记观看状态",
            {"movie_number": movie_number},
        )

    now = utc_now_for_db()
    with get_database().atomic():
        if state == "watched":
            updated = 0
            for media in media_items:
                duration_seconds = int(media.duration_seconds or 0)
                if duration_seconds <= 0:
                    continue
                progress = MediaProgress.get_or_none(MediaProgress.media == media)
                if progress is None:
                    MediaProgress.create(
                        media=media,
                        position_seconds=duration_seconds,
                        last_watched_at=now,
                    )
                else:
                    progress.position_seconds = duration_seconds
                    progress.last_watched_at = now
                    progress.save()
                updated += 1
            if updated == 0:
                raise ApiError(
                    409,
                    "movie_duration_unavailable",
                    "媒体时长未知，无法标记已看",
                    {"movie_number": movie_number},
                )
        else:
            MediaProgress.delete().where(
                MediaProgress.media.in_([media.id for media in media_items])
            ).execute()

    return MovieWatchStateResource(movie_number=movie_number, state=state)
