"""播放列表 service。

负责自定义播放列表和系统播放列表的增删改查，以及影片和播放列表之间的关系维护。
阅读入口建议从 ``list_playlists``、``list_playlist_movies``、``touch_recently_played`` 开始。
"""

from peewee import EXCLUDED, JOIN, Case, fn

from src.common.errors import ApiError
from src.common.movie_numbers import normalize_movie_number
from src.common.runtime_time import utc_now_for_db
from src.i18n.playlist_names import system_playlist_reserved_names
from src.model import (
    PLAYLIST_KIND_CUSTOM,
    PLAYLIST_KIND_FAVORITES,
    PLAYLIST_KIND_RECENTLY_PLAYED,
    PLAYLIST_KIND_SMART,
    RECENTLY_PLAYED_PLAYLIST_DESCRIPTION,
    RECENTLY_PLAYED_PLAYLIST_NAME,
    SYSTEM_PLAYLIST_KINDS,
    Media,
    Movie,
    MovieRating,
    Playlist,
    PlaylistMovie,
    get_database,
)
from src.schema.catalog.movies import (
    MovieListStatus,
    MovieSubtitleStatus,
    MovieWatchStatus,
    TagMatchMode,
)
from src.schema.collections.playlists import (
    PlaylistCreateRequest,
    PlaylistMovieBatchAddResponse,
    PlaylistMovieBatchAddSkippedItem,
    PlaylistMovieListItemResource,
    PlaylistResolutionOption,
    PlaylistResource,
    PlaylistUpdateRequest,
    SmartPlaylistFilterResource,
)
from src.schema.common.pagination import PageResponse
from src.schema.common.playlists import PlaylistSummaryResource
from src.service.catalog import movie_query_service
from src.service.catalog.movie_query_service import (
    RESOLUTION_LEVELS,
    attach_movie_list_media,
    resolution_interval,
    resolution_level_expression,
)
from src.service.helpers import (
    build_ordered_expressions,
    count_by_owner,
    ensure_unique_name,
    find_movie_by_number,
    load_movies_by_numbers,
    playable_exists_expression,
    require_by_id,
    require_movie_by_number,
    with_movie_card_relations,
)

# 系统列表内部展示次序：收藏在前，最近播放在后，自定义列表最后。
_SYSTEM_KIND_ORDER = (
    (PLAYLIST_KIND_FAVORITES, 0),
    (PLAYLIST_KIND_RECENTLY_PLAYED, 1),
)

SYSTEM_KINDS = set(SYSTEM_PLAYLIST_KINDS)
# 成员可由用户增删的列表：自定义列表 + 系统收藏；最近播放由播放进度维护。
MEMBER_MUTABLE_KINDS = {PLAYLIST_KIND_CUSTOM, PLAYLIST_KIND_FAVORITES}
# 系统列表在所有语言下的名字都是保留名，避免界面出现两个同名列表。
RESERVED_NAMES = system_playlist_reserved_names()


def _playlist_system_order():
    """让系统播放列表固定排在普通列表之前，并给系统列表内部稳定次序。"""
    return Case(Playlist.kind, _SYSTEM_KIND_ORDER, len(_SYSTEM_KIND_ORDER))


def _max_bitrate_subquery():
    """查询影片全部有效媒体中的最高码率，供列表按码率排序。

    bit_rate 存在 ``video_info->'video'->>'bit_rate'``（TEXT 列需先 ``::json``），
    缺省/空串一律按 0 兜底参与排序，避免丢行。
    """
    bit_rate_text = fn.NULLIF(
        fn.json_extract_path_text(Media.video_info.cast("json"), "video", "bit_rate"),
        "",
    )
    return Media.select(fn.COALESCE(fn.MAX(bit_rate_text.cast("bigint")), 0)).where(
        Media.movie == Movie.movie_number,
        Media.valid == True,
    )


def _build_playlist_sort(sort: str | None):
    """复用影片列表统一排序（含 ``my_score``、``dimension_<id>``），并补充播放列表独有的 ``bitrate``。"""
    return movie_query_service.build_movie_list_sort(
        sort,
        error_code="invalid_playlist_filter",
        allow_added_at=True,
        extra_sort_builders={
            "bitrate": lambda _field, direction: build_ordered_expressions(
                _max_bitrate_subquery(),
                direction,
                tie_breaker=Movie.id,
            )
        },
        default=None,
    )


def _normalize_name(name: str) -> str:
    normalized = name.strip()
    if not normalized:
        raise ApiError(422, "validation_error", "List name cannot be empty")
    return normalized


def _ensure_name_available(name: str, exclude_playlist_id: int | None = None) -> None:
    """校验片单名唯一；更新时允许排除当前片单自己。"""
    if name in RESERVED_NAMES:
        raise ApiError(
            409,
            "playlist_reserved_name",
            "List name is reserved",
            {"name": name},
        )
    ensure_unique_name(
        Playlist,
        name,
        exclude_id=exclude_playlist_id,
        error_code="playlist_name_conflict",
        error_message="List name already exists",
    )


def _require_playlist(playlist_id: int) -> Playlist:
    return require_by_id(Playlist, playlist_id, "playlist", error_message="List not found")


def _require_custom_playlist(playlist_id: int) -> Playlist:
    """确保调用方操作的是自定义片单，而不是系统维护的片单。"""
    playlist = _require_playlist(playlist_id)
    if playlist.kind in SYSTEM_KINDS:
        raise ApiError(
            409,
            "playlist_managed_by_system",
            "List is managed by the system",
            {"playlist_id": playlist.id},
        )
    return playlist


def _require_member_mutable_playlist(playlist_id: int) -> Playlist:
    """允许自定义片单和收藏增删影片；最近播放和智能片单不接受手工增删。"""
    playlist = _require_playlist(playlist_id)
    if playlist.kind == PLAYLIST_KIND_SMART:
        raise ApiError(
            409,
            "smart_playlist_membership_read_only",
            "智能片单的影片由筛选条件自动维护",
            {"playlist_id": playlist.id},
        )
    if playlist.kind not in MEMBER_MUTABLE_KINDS:
        raise ApiError(
            409,
            "playlist_managed_by_system",
            "List is managed by the system",
            {"playlist_id": playlist.id},
        )
    return playlist


def _smart_filter(playlist: Playlist) -> SmartPlaylistFilterResource:
    return SmartPlaylistFilterResource.model_validate(playlist.filter_json or {})


def _smart_movie_filters(saved: SmartPlaylistFilterResource) -> dict:
    """把保存的筛选快照翻译成影片列表查询参数。

    空标签列表在影片列表语义里表示「不筛标签」，必须传 None；
    传空列表会被当成「命中 0 个标签」而清空整个列表。
    """
    return {
        "statuses": saved.statuses or None,
        "status_match": saved.status_match,
        "watch_statuses": saved.watch_statuses or None,
        "watch_match": saved.watch_match,
        "subtitle_status": saved.subtitle_status,
        "collection_type": saved.collection_type,
        "number_source": saved.number_source,
        "years": saved.years,
        "release_recent_days": saved.release_recent_days,
        "added_recent_days": saved.added_recent_days,
        "resolutions": saved.resolutions or None,
        "tag_ids": saved.tag_ids or None,
        "tag_match": saved.tag_match,
        "exclude_tag_ids": saved.exclude_tag_ids or None,
        "media_tag_ids": saved.media_tag_ids or None,
        "media_tag_match": saved.media_tag_match,
        "actor_age_min": saved.actor_age_min,
        "actor_age_max": saved.actor_age_max,
        "heat_min": saved.heat_min,
        "heat_max": saved.heat_max,
        "actor_ids": saved.actor_ids or None,
        "actor_match": saved.actor_match,
        "actor_counts": saved.actor_counts or None,
        "actor_subscription": saved.actor_subscription,
        "maker_names": saved.maker_names or None,
        "series_ids": saved.series_ids or None,
    }


def _playlist_movie_count(playlist: Playlist) -> int:
    if playlist.kind == PLAYLIST_KIND_SMART:
        return movie_query_service.count_movies(**_smart_movie_filters(_smart_filter(playlist)))
    return count_by_owner(PlaylistMovie, PlaylistMovie.playlist, [playlist.id]).get(
        playlist.id, 0
    )


def get_system_playlist_id(kind: str) -> int | None:
    playlist = Playlist.get_or_none(Playlist.kind == kind)
    return None if playlist is None else playlist.id


def list_playlists(include_system: bool = True) -> list[PlaylistResource]:
    """列出播放列表，并补上每个列表的影片数量。"""
    query = Playlist.select().order_by(
        _playlist_system_order().asc(),
        Playlist.updated_at.desc(),
        Playlist.id.desc(),
    )
    if not include_system:
        query = query.where(Playlist.kind.not_in(SYSTEM_KINDS))
    playlists = list(query)
    counts = count_by_owner(
        PlaylistMovie, PlaylistMovie.playlist, [playlist.id for playlist in playlists]
    )
    return [
        PlaylistResource.from_playlist(
            playlist,
            movie_count=(
                movie_query_service.count_movies(
                    **_smart_movie_filters(_smart_filter(playlist))
                )
                if playlist.kind == PLAYLIST_KIND_SMART
                else counts.get(playlist.id, 0)
            ),
        )
        for playlist in playlists
    ]


def create_playlist(payload: PlaylistCreateRequest) -> PlaylistResource:
    is_smart = payload.kind == PLAYLIST_KIND_SMART
    if is_smart and payload.filter is None:
        raise ApiError(
            422,
            "smart_playlist_filter_required",
            "智能片单必须提供筛选条件",
        )
    if not is_smart and payload.filter is not None:
        raise ApiError(
            422,
            "smart_playlist_filter_not_supported",
            "普通片单不支持筛选条件",
        )
    if payload.filter is not None:
        # 分辨率档位是静态枚举，写入时就校验，避免坏值让列表读取整体 422。
        for resolution in payload.filter.resolutions:
            resolution_interval(resolution)
    name = _normalize_name(payload.name)
    _ensure_name_available(name)
    playlist = Playlist.create(
        name=name,
        description=(payload.description or "").strip(),
        kind=payload.kind,
        filter_json=payload.filter.model_dump() if payload.filter else None,
    )
    movie_count = (
        movie_query_service.count_movies(**_smart_movie_filters(payload.filter))
        if is_smart and payload.filter is not None
        else 0
    )
    return PlaylistResource.from_playlist(playlist, movie_count=movie_count)


def get_playlist(playlist_id: int) -> PlaylistResource:
    playlist = _require_playlist(playlist_id)
    return PlaylistResource.from_playlist(
        playlist,
        movie_count=_playlist_movie_count(playlist),
    )


def update_playlist(playlist_id: int, payload: PlaylistUpdateRequest) -> PlaylistResource:
    playlist = _require_custom_playlist(playlist_id)
    update_data = payload.model_dump(exclude_unset=True, by_alias=False)
    if not update_data:
        raise ApiError(422, "validation_error", "At least one field must be provided")

    # 名称和描述都是局部可更新字段，未传的字段保持原值。
    if "name" in update_data:
        name = _normalize_name(update_data["name"])
        _ensure_name_available(name, exclude_playlist_id=playlist.id)
        playlist.name = name

    if "description" in update_data:
        playlist.description = (update_data["description"] or "").strip()

    if "filter" in update_data:
        if playlist.kind != PLAYLIST_KIND_SMART:
            raise ApiError(
                422,
                "smart_playlist_filter_not_supported",
                "普通片单不支持筛选条件",
            )
        if payload.filter is None:
            raise ApiError(
                422,
                "smart_playlist_filter_required",
                "智能片单必须提供筛选条件",
            )
        for resolution in payload.filter.resolutions:
            resolution_interval(resolution)
        playlist.filter_json = payload.filter.model_dump()

    playlist.updated_at = utc_now_for_db()
    playlist.save()
    return PlaylistResource.from_playlist(
        playlist,
        movie_count=_playlist_movie_count(playlist),
    )


def delete_playlist(playlist_id: int) -> None:
    playlist = _require_custom_playlist(playlist_id)
    playlist.delete_instance(recursive=True)


def list_playlist_movies(
    playlist_id: int,
    page: int = 1,
    page_size: int = 20,
    *,
    sort: str | None = None,
    resolution: str | None = None,
    watch_status: MovieWatchStatus = MovieWatchStatus.ALL,
    statuses: list[MovieListStatus] | None = None,
    status_match: TagMatchMode | None = None,
    watch_statuses: list[MovieWatchStatus] | None = None,
    watch_match: TagMatchMode | None = None,
    subtitle_status: MovieSubtitleStatus | None = None,
    years: list[int] | None = None,
    resolutions: list[str] | None = None,
    tag_ids: list[int] | None = None,
    tag_match: TagMatchMode | None = None,
    media_tag_ids: list[int] | None = None,
    media_tag_match: TagMatchMode | None = None,
) -> PageResponse[PlaylistMovieListItemResource]:
    """列出列表内影片，支持完整的详情页临时筛选与统一排序。

    智能列表以保存条件为基座，临时参数按维度覆盖；普通播放列表直接应用
    临时参数。不传 ``sort`` 时智能列表使用保存排序，普通列表按最近触达倒序。
    """
    playlist = _require_playlist(playlist_id)
    effective_resolutions = (
        resolutions
        if resolutions is not None
        else ([resolution] if resolution is not None else None)
    )
    effective_watch_statuses = (
        watch_statuses
        if watch_statuses is not None
        else (
            [watch_status]
            if watch_status is not None and watch_status != MovieWatchStatus.ALL
            else None
        )
    )
    for value in effective_resolutions or []:
        resolution_interval(value)

    # None 表示沿用智能列表保存值；标签空列表转 None，避免被解释成「命中 0 个标签」。
    raw_temp = {
        "statuses": statuses,
        "status_match": status_match,
        "watch_statuses": effective_watch_statuses,
        "watch_match": watch_match,
        "subtitle_status": subtitle_status,
        "years": years,
        "resolutions": effective_resolutions,
        "tag_ids": tag_ids,
        "tag_match": tag_match,
        "media_tag_ids": media_tag_ids,
        "media_tag_match": media_tag_match,
    }
    temporary_filters = {
        key: (val or None) if key in ("tag_ids", "media_tag_ids") else val
        for key, val in raw_temp.items()
        if val is not None
    }

    is_smart = playlist.kind == PLAYLIST_KIND_SMART
    can_play = playable_exists_expression().alias("can_play")
    if is_smart:
        saved = _smart_filter(playlist)
        filters = {**_smart_movie_filters(saved), **temporary_filters}
        if temporary_filters.get("years"):
            filters["release_recent_days"] = None
        base_query = movie_query_service.filtered_movies_query(**filters)
        total = base_query.count()
        effective_sort = sort
        if sort and sort.strip():
            order_by = _build_playlist_sort(sort)
        else:
            effective_sort = saved.sort
            try:
                order_by = _build_playlist_sort(saved.sort)
            except ApiError:
                # 保存的排序可能因评分维度被删等原因失效，退回默认排序保持列表可用。
                order_by = None
                effective_sort = None
        if order_by is None:
            order_by = [Movie.movie_number.asc()]
            effective_sort = None
        movie_query = base_query.select(Movie, can_play)
    else:
        base_query = (
            Movie.select()
            .join(PlaylistMovie, on=(PlaylistMovie.movie == Movie.id), attr="playlist_link")
            .where(PlaylistMovie.playlist == playlist)
        )
        if any(
            bool(temporary_filters.get(k))
            for k in (
                "statuses",
                "watch_statuses",
                "years",
                "resolutions",
                "tag_ids",
                "media_tag_ids",
            )
        ) or temporary_filters.get("subtitle_status") not in (
            None,
            MovieSubtitleStatus.ALL,
        ):
            base_query = base_query.where(
                Movie.id.in_(
                    movie_query_service.filtered_movies_query(**temporary_filters).select(
                        Movie.id
                    )
                )
            )
        total = base_query.count()
        effective_sort = sort
        order_by = _build_playlist_sort(sort) or [
            PlaylistMovie.updated_at.desc(),
            PlaylistMovie.id.desc(),
        ]
        movie_query = base_query.select(Movie, PlaylistMovie, can_play).switch(Movie)

    query, _thin_cover_alias = with_movie_card_relations(movie_query)
    if movie_query_service.needs_rating_join(effective_sort):
        query = query.switch(Movie).join(
            MovieRating, JOIN.LEFT_OUTER, on=(MovieRating.movie == Movie.id)
        )
    start = max(page - 1, 0) * page_size
    movies = list(query.order_by(*order_by).offset(start).limit(page_size))
    attach_movie_list_media(movies)
    for movie in movies:
        # 智能列表没有关系行，用影片自身更新时间保持接口字段稳定。
        movie.playlist_item_updated_at = (
            movie.updated_at if is_smart else movie.playlist_link.updated_at
        )
    return PageResponse[PlaylistMovieListItemResource](
        items=PlaylistMovieListItemResource.from_items(movies),
        page=page,
        page_size=page_size,
        total=total,
    )


def list_playlist_resolutions(playlist_id: int) -> list[PlaylistResolutionOption]:
    """聚合播放列表内影片覆盖的分辨率档位（去重、按档位从高到低），供前端渲染筛选项。

    每部影片按其最高分辨率媒体归入唯一档位（8K/4K 互斥），与筛选语义一致。
    """
    playlist = _require_playlist(playlist_id)
    if playlist.kind == PLAYLIST_KIND_SMART:
        base = movie_query_service.filtered_movies_query(
            **_smart_movie_filters(_smart_filter(playlist))
        )
    else:
        base = (
            Movie.select()
            .join(PlaylistMovie, on=(PlaylistMovie.movie == Movie.id))
            .where(PlaylistMovie.playlist == playlist)
        )
    max_level = fn.MAX(resolution_level_expression())
    # SQL 层只按影片聚合最高档位序号，分桶落在 Python，避免聚合函数进 GROUP BY。
    query = (
        base.select(Movie.id, max_level.alias("max_level"))
        .join(Media, on=(Media.movie == Movie.movie_number))
        .where(Media.valid == True, Media.resolution.regexp(r"^\d+x\d+$"))
        .group_by(Movie.id)
    )
    counts: dict[str, int] = {}
    for row in query:
        if row.max_level is None:
            continue
        label = next(
            (name for name, threshold in RESOLUTION_LEVELS if row.max_level >= threshold),
            None,
        )
        if label is not None:
            counts[label] = counts.get(label, 0) + 1
    return [
        PlaylistResolutionOption(resolution=label, count=counts[label])
        for label, _threshold in RESOLUTION_LEVELS
        if counts.get(label, 0) > 0
    ]


def _upsert_playlist_movies(playlist: Playlist, movie_ids: list[int]) -> None:
    unique_ids = list(dict.fromkeys(movie_ids))
    if not unique_ids:
        return
    touched_at = utc_now_for_db()
    rows = [
        {
            "playlist": playlist.id,
            "movie": movie_id,
            "created_at": touched_at,
            "updated_at": touched_at,
        }
        for movie_id in unique_ids
    ]
    with get_database().atomic():
        PlaylistMovie.insert_many(rows).on_conflict(
            conflict_target=[PlaylistMovie.playlist, PlaylistMovie.movie],
            update={PlaylistMovie.updated_at: EXCLUDED.updated_at},
        ).execute()
        # 无论是新加还是重新加入，都把列表本身更新时间往前推，便于 UI 按最近活跃排序。
        playlist.updated_at = touched_at
        playlist.save(only=[Playlist.updated_at])


def add_movie_to_playlist(playlist_id: int, movie_number: str) -> None:
    playlist = _require_member_mutable_playlist(playlist_id)
    movie = require_movie_by_number(movie_number, error_message="Movie not found")
    _upsert_playlist_movies(playlist, [movie.id])


def add_movies_to_playlist(
    playlist_id: int,
    movie_numbers: list[str],
) -> PlaylistMovieBatchAddResponse:
    """批量加入影片；不存在的番号跳过，其余成员幂等写入。"""
    playlist = _require_member_mutable_playlist(playlist_id)
    movies_by_key = load_movies_by_numbers(movie_numbers)
    found_movies: list[Movie] = []
    skipped: list[PlaylistMovieBatchAddSkippedItem] = []
    for n in movie_numbers:
        movie = movies_by_key.get(normalize_movie_number(n) or n)
        if movie is None:
            skipped.append(
                PlaylistMovieBatchAddSkippedItem(
                    movie_number=n, reason="movie_not_found"
                )
            )
        else:
            found_movies.append(movie)
    _upsert_playlist_movies(playlist, [movie.id for movie in found_movies])
    return PlaylistMovieBatchAddResponse(
        requested_count=len(movie_numbers),
        updated_count=len(found_movies),
        skipped_count=len(skipped),
        skipped=skipped,
    )


def remove_movie_from_playlist(playlist_id: int, movie_number: str) -> None:
    playlist = _require_member_mutable_playlist(playlist_id)
    movie = find_movie_by_number(movie_number)
    if movie is None:
        return
    deleted_count = (
        PlaylistMovie.delete()
        .where(
            PlaylistMovie.playlist == playlist,
            PlaylistMovie.movie == movie,
        )
        .execute()
    )
    if deleted_count:
        playlist.updated_at = utc_now_for_db()
        playlist.save(only=[Playlist.updated_at])


def touch_recently_played(movie: Movie) -> None:
    """把影片写入系统最近播放列表，并刷新排序时间。"""
    playlist = Playlist.get_or_none(Playlist.kind == PLAYLIST_KIND_RECENTLY_PLAYED)
    if playlist is None:
        playlist = Playlist.create(
            kind=PLAYLIST_KIND_RECENTLY_PLAYED,
            name=RECENTLY_PLAYED_PLAYLIST_NAME,
            description=RECENTLY_PLAYED_PLAYLIST_DESCRIPTION,
        )
    _upsert_playlist_movies(playlist, [movie.id])


def list_movie_playlists(movie: Movie) -> list[PlaylistSummaryResource]:
    playlists = list(
        Playlist.select()
        .join(PlaylistMovie)
        .where(PlaylistMovie.movie == movie)
        .order_by(
            _playlist_system_order().asc(),
            Playlist.name.asc(),
            Playlist.id.asc(),
        )
    )
    return [PlaylistSummaryResource.from_playlist(playlist) for playlist in playlists]
