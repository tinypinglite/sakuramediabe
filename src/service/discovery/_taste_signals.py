"""发现域共享的用户口味种子、观看记录、标签聚合与女优去重辅助模块。"""

from __future__ import annotations

import itertools
import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from peewee import JOIN, fn

from src.model import (
    PLAYLIST_KIND_CUSTOM,
    PLAYLIST_KIND_FAVORITES,
    PLAYLIST_KIND_RECENTLY_PLAYED,
    VIEW_HISTORY_ENTITY_MOVIE,
    Actor,
    Media,
    MediaClip,
    MediaPoint,
    MediaProgress,
    Movie,
    MovieActor,
    MovieRating,
    MovieTag,
    Playlist,
    PlaylistMovie,
    Tag,
    ViewHistory,
)
from src.service.catalog.actor_service import FEMALE_GENDER
from src.service.catalog.movie_query_service import WATCHING_MIN_POSITION_SECONDS

FAVORITES_SEED_WEIGHT = 3.0
CUSTOM_PLAYLIST_SEED_WEIGHT = 2.0
MOMENT_CLIP_SEED_WEIGHT = 1.5
RECENT_PLAY_SEED_LIMIT = 100
RECENT_PLAY_MAX_WEIGHT = 1.0
RECENT_PLAY_MIN_WEIGHT = 0.4
HIGH_RATING_MAX_BONUS = 2.5
LOW_RATING_MEAN_MARGIN = 0.5
KNOWN_ACTRESS_FALLBACK_LIMIT = 30

# shortcut: 技术属性标签用固定名单排除，出现新变体时补名字；需要用户自定义时再迁到配置。
# 不能按全库频率过滤：巨乳、中出、单体作品同样高频，但属于用户口味。
TASTE_TAG_EXCLUDE_NAMES = frozenset(
    {
        "4K",
        "VR",
        "高清",
        "HDTV",
        "数位马赛克",
        "薄马赛克",
        "ハイビジョン(HD)",
        "高品质VR",
        "HD高画質ムービー",
        "ストリーミング配信",
        "独占配信",
        "60fps",
    }
)


@dataclass(frozen=True, slots=True)
class TasteSignals:
    """每日推荐与片库漫游共用的用户信号快照。"""

    raw_seed_weights: dict[int, float]
    compressed_seed_weights: dict[int, float]
    recent_seed_ids: list[int]
    favorite_movie_ids: set[int]
    moment_movie_ids: set[int]
    high_rated_ids: set[int]
    low_rated_ids: set[int]
    watched_at_by_movie_id: dict[int, datetime | None]
    seed_actress_weights: dict[int, float]
    seed_movie_actresses: dict[int, list[int]]
    subscribed_actor_ids: set[int]
    known_actress_ids: set[int]


def _normalize_comparable_dt(value: datetime) -> datetime:
    return value.replace(tzinfo=None) if value.tzinfo is not None else value


def _merge_latest_timestamp(
    existing: datetime | None,
    incoming: datetime | None,
) -> datetime | None:
    if incoming is None:
        return existing
    if existing is None:
        return incoming
    if _normalize_comparable_dt(incoming) > _normalize_comparable_dt(existing):
        return incoming
    return existing


def watched_movie_exists_expression():
    """构造「影片有播放记录（最近播放片单 ∪ 进度 > 10s）」的 SQL EXISTS 表达式。"""
    in_recent_playlist = fn.EXISTS(
        PlaylistMovie.select(PlaylistMovie.id)
        .join(Playlist, JOIN.INNER, on=(PlaylistMovie.playlist == Playlist.id))
        .where(
            Playlist.kind == PLAYLIST_KIND_RECENTLY_PLAYED,
            PlaylistMovie.movie == Movie.id,
        )
    )
    has_media_progress = fn.EXISTS(
        Media.select(Media.id)
        .join(MediaProgress, JOIN.INNER, on=(MediaProgress.media == Media.id))
        .where(
            Media.movie == Movie.movie_number,
            MediaProgress.position_seconds > WATCHING_MIN_POSITION_SECONDS,
        )
    )
    return in_recent_playlist | has_media_progress


def viewed_movie_exists_expression():
    """构造「影片在最近浏览记录中」的 SQL EXISTS 表达式。"""
    return fn.EXISTS(
        ViewHistory.select(ViewHistory.id).where(
            ViewHistory.entity_type == VIEW_HISTORY_ENTITY_MOVIE,
            ViewHistory.entity_id == Movie.id,
        )
    )


def load_playlist_movie_rows(
    *,
    eligible_only: bool = False,
) -> list[tuple[int, str, str | None, datetime | None, bool, bool]]:
    """一次查询读取最近播放、收藏与自定义片单条目，供口味画像与推荐信号共用。"""
    query = (
        PlaylistMovie.select(
            PlaylistMovie.movie,
            Playlist.kind,
            Playlist.owner_plugin_id,
            PlaylistMovie.updated_at,
            Movie.is_collection,
            Movie.is_blacklisted,
        )
        .join(Playlist, JOIN.INNER, on=(PlaylistMovie.playlist == Playlist.id))
        .switch(PlaylistMovie)
        .join(Movie, JOIN.INNER, on=(PlaylistMovie.movie == Movie.id))
        .where(
            Playlist.kind.in_(
                [
                    PLAYLIST_KIND_RECENTLY_PLAYED,
                    PLAYLIST_KIND_FAVORITES,
                    PLAYLIST_KIND_CUSTOM,
                ]
            )
        )
    )
    if eligible_only:
        query = query.where(Movie.is_blacklisted == False, Movie.is_collection == False)
    rows = query.order_by(PlaylistMovie.updated_at.desc(), PlaylistMovie.id.desc()).tuples()
    return [
        (
            int(movie_id),
            kind,
            owner_plugin_id,
            updated_at,
            bool(is_collection),
            bool(is_blacklisted),
        )
        for movie_id, kind, owner_plugin_id, updated_at, is_collection, is_blacklisted in rows
    ]


def _load_playlist_signals(
    candidate_ids: set[int] | None,
) -> tuple[list[tuple[int, datetime | None, bool]], set[int], set[int]]:
    """读取最近播放、收藏与用户自定义片单条目。"""
    recent_entries: list[tuple[int, datetime | None, bool]] = []
    favorite_ids: set[int] = set()
    custom_ids: set[int] = set()
    for mid, kind, owner_plugin_id, updated_at, is_collection, is_blacklisted in (
        load_playlist_movie_rows()
    ):
        eligible = not is_collection and not is_blacklisted
        if kind == PLAYLIST_KIND_RECENTLY_PLAYED:
            recent_entries.append((mid, updated_at, eligible))
            continue
        if not eligible or (candidate_ids is not None and mid not in candidate_ids):
            continue
        if kind == PLAYLIST_KIND_FAVORITES:
            favorite_ids.add(mid)
        elif kind == PLAYLIST_KIND_CUSTOM and owner_plugin_id is None:
            custom_ids.add(mid)
    return recent_entries, favorite_ids, custom_ids


def _load_progress_watched_entries() -> list[tuple[int, datetime | None]]:
    """读取播放进度超过起播阈值的影片及其最近观看时间。"""
    rows = (
        Movie.select(Movie.id, MediaProgress.last_watched_at)
        .join(Media, JOIN.INNER, on=(Media.movie == Movie.movie_number))
        .join(MediaProgress, JOIN.INNER, on=(MediaProgress.media == Media.id))
        .where(MediaProgress.position_seconds > WATCHING_MIN_POSITION_SECONDS)
        .tuples()
    )
    return [(int(movie_id), last_watched_at) for movie_id, last_watched_at in rows]


def _build_watched_map(
    recent_entries: Sequence[tuple[int, datetime | None, bool]],
    progress_entries: Sequence[tuple[int, datetime | None]],
    *,
    candidate_ids: set[int] | None = None,
) -> dict[int, datetime | None]:
    watched: dict[int, datetime | None] = {}
    pairs = itertools.chain(
        ((movie_id, updated_at) for movie_id, updated_at, _ in recent_entries),
        progress_entries,
    )
    for movie_id, timestamp in pairs:
        if candidate_ids is not None and movie_id not in candidate_ids:
            continue
        watched[movie_id] = (
            _merge_latest_timestamp(watched[movie_id], timestamp)
            if movie_id in watched
            else timestamp
        )
    return watched


def load_subscribed_actor_ids() -> set[int]:
    rows = (
        Actor.select(Actor.id)
        .where(Actor.is_subscribed == True, Actor.merged_into.is_null())
        .tuples()
    )
    return {int(actor_id) for (actor_id,) in rows}


def load_movie_diversity_actor_ids(
    movie_ids: Sequence[int],
    *,
    female_only: bool = False,
) -> dict[int, list[int]]:
    """批量加载影片演员 ID：默认优先女优、缺女优时回退全演员；female_only 时只取女优。"""
    unique_ids = [int(movie_id) for movie_id in dict.fromkeys(movie_ids)]
    if not unique_ids:
        return {}

    query = (
        MovieActor.select(MovieActor.movie, MovieActor.actor, Actor.gender)
        .join(Actor, JOIN.INNER, on=(MovieActor.actor == Actor.id))
        .where(
            MovieActor.movie.in_(unique_ids),
            Actor.merged_into.is_null(),
        )
    )
    if female_only:
        query = query.where(Actor.gender == FEMALE_GENDER)

    female_by_movie: dict[int, set[int]] = defaultdict(set)
    all_by_movie: dict[int, set[int]] = defaultdict(set)
    for movie_id, actor_id, gender in query.tuples():
        mid = int(movie_id)
        aid = int(actor_id)
        all_by_movie[mid].add(aid)
        if gender == FEMALE_GENDER:
            female_by_movie[mid].add(aid)

    result: dict[int, list[int]] = {}
    for mid in unique_ids:
        actors = (
            female_by_movie.get(mid)
            if female_only
            else (female_by_movie.get(mid) or all_by_movie.get(mid))
        )
        if actors:
            result[mid] = sorted(actors)
    return result


def rank_seed_tags(
    seed_weights: dict[int, float],
    *,
    limit: int | None = None,
    min_movie_count: int = 1,
    high_rated_ids: set[int] | None = None,
) -> tuple[list[tuple[int, str, int, float]], set[int]]:
    """聚合种子影片的非技术标签权重，返回按权重排序的 (tag_id, name, count, weight) 与高分命中标签集合。"""
    if not seed_weights:
        return [], set()

    stats: dict[int, list[float]] = defaultdict(lambda: [0, 0.0])
    names: dict[int, str] = {}
    high_rated_tag_ids: set[int] = set()
    rows = (
        MovieTag.select(MovieTag.movie, MovieTag.tag, Tag.name)
        .join(Tag, JOIN.INNER, on=(MovieTag.tag == Tag.id))
        .where(
            MovieTag.movie.in_(list(seed_weights)),
            Tag.name.not_in(list(TASTE_TAG_EXCLUDE_NAMES)),
        )
        .tuples()
    )
    for movie_id, tag_id, name in rows:
        mid = int(movie_id)
        tid = int(tag_id)
        stats[tid][0] += 1
        stats[tid][1] += seed_weights.get(mid, 0.0)
        names[tid] = str(name)
        if high_rated_ids and mid in high_rated_ids:
            high_rated_tag_ids.add(tid)

    ranked = sorted(
        (
            (tag_id, names[tag_id], int(count), score)
            for tag_id, (count, score) in stats.items()
            if count >= min_movie_count
        ),
        key=lambda item: (-item[3], -item[2], item[0]),
    )
    if limit is not None:
        ranked = ranked[:limit]
    return ranked, high_rated_tag_ids


def _load_moment_and_clip_movies(
    candidate_ids: set[int] | None,
) -> tuple[set[int], set[int]]:
    """读取用户打过 JAV 时刻或切过片段的有效影片 ID。"""
    point_rows = (
        Movie.select(Movie.id)
        .join(
            MediaPoint,
            JOIN.INNER,
            on=(Movie.movie_number == MediaPoint.movie_number),
        )
        .where(
            MediaPoint.video_item_id.is_null(),
            MediaPoint.movie_number.is_null(False),
            Movie.is_collection == False,
            Movie.is_blacklisted == False,
        )
        .distinct()
        .tuples()
    )
    clip_rows = (
        Movie.select(Movie.id)
        .join(
            MediaClip,
            JOIN.INNER,
            on=(Movie.movie_number == MediaClip.movie_number),
        )
        .where(
            MediaClip.movie_number.is_null(False),
            Movie.is_collection == False,
            Movie.is_blacklisted == False,
        )
        .distinct()
        .tuples()
    )
    moment_ids = {
        int(movie_id)
        for (movie_id,) in point_rows
        if candidate_ids is None or int(movie_id) in candidate_ids
    }
    clip_ids = {
        int(movie_id)
        for (movie_id,) in clip_rows
        if candidate_ids is None or int(movie_id) in candidate_ids
    }
    return moment_ids, clip_ids


def load_taste_signals(
    candidate_ids: set[int] | None = None,
    *,
    include_watched_map: bool = True,
) -> TasteSignals:
    """汇总观看记录、多源口味种子、可选个人评分与女优压缩权重。"""
    recent_entries, favorite_ids, custom_ids = _load_playlist_signals(candidate_ids)
    watched_at_by_movie_id = (
        _build_watched_map(
            recent_entries,
            _load_progress_watched_entries(),
            candidate_ids=candidate_ids,
        )
        if include_watched_map
        else {}
    )

    recent_seed_ids: list[int] = []
    seen_recent: set[int] = set()
    for movie_id, _updated_at, eligible in recent_entries:
        if not eligible or movie_id in seen_recent:
            continue
        if candidate_ids is not None and movie_id not in candidate_ids:
            continue
        seen_recent.add(movie_id)
        recent_seed_ids.append(movie_id)
        if len(recent_seed_ids) >= RECENT_PLAY_SEED_LIMIT:
            break

    moment_ids, clip_ids = _load_moment_and_clip_movies(candidate_ids)

    raw_weights: dict[int, float] = defaultdict(float)
    for movie_id in favorite_ids:
        raw_weights[movie_id] += FAVORITES_SEED_WEIGHT
    for movie_id in custom_ids:
        raw_weights[movie_id] += CUSTOM_PLAYLIST_SEED_WEIGHT
    for movie_id in moment_ids | clip_ids:
        raw_weights[movie_id] += MOMENT_CLIP_SEED_WEIGHT

    recent_total = len(recent_seed_ids)
    for index, movie_id in enumerate(recent_seed_ids):
        if recent_total <= 1:
            weight = RECENT_PLAY_MAX_WEIGHT
        else:
            decay = (RECENT_PLAY_MAX_WEIGHT - RECENT_PLAY_MIN_WEIGHT) * (
                index / (recent_total - 1)
            )
            weight = RECENT_PLAY_MAX_WEIGHT - decay
        raw_weights[movie_id] += weight

    high_rated_ids: set[int] = set()
    low_rated_ids: set[int] = set()
    rating_rows = list(
        MovieRating.select(MovieRating.movie, MovieRating.total_score)
        .join(Movie, JOIN.INNER, on=(MovieRating.movie == Movie.id))
        .where(Movie.is_collection == False, Movie.is_blacklisted == False)
        .tuples()
    )
    if rating_rows:
        scores = [float(total_score or 0.0) for _, total_score in rating_rows]
        mean_score = sum(scores) / len(scores)
        max_above = max(
            (score - mean_score for score in scores if score > mean_score),
            default=0.0,
        )
        above_scale = max(max_above, 1.0)
        for movie_id, raw_score in rating_rows:
            mid = int(movie_id)
            if candidate_ids is not None and mid not in candidate_ids:
                continue
            score = float(raw_score or 0.0)
            if score > mean_score:
                bonus = min(
                    HIGH_RATING_MAX_BONUS,
                    HIGH_RATING_MAX_BONUS * ((score - mean_score) / above_scale),
                )
                raw_weights[mid] += bonus
                high_rated_ids.add(mid)
            elif score < mean_score - LOW_RATING_MEAN_MARGIN:
                low_rated_ids.add(mid)
                raw_weights.pop(mid, None)

    raw_seed_weights = {
        movie_id: weight for movie_id, weight in raw_weights.items() if weight > 0
    }
    seed_movie_actresses = load_movie_diversity_actor_ids(
        list(raw_seed_weights), female_only=True
    )

    actress_seed_counts: dict[int, int] = defaultdict(int)
    for actor_ids in seed_movie_actresses.values():
        for actor_id in actor_ids:
            actress_seed_counts[actor_id] += 1

    compressed_seed_weights: dict[int, float] = {}
    seed_actress_weights: dict[int, float] = defaultdict(float)
    for movie_id, weight in raw_seed_weights.items():
        actor_ids = seed_movie_actresses.get(movie_id, [])
        if actor_ids:
            max_count = max(actress_seed_counts[actor_id] for actor_id in actor_ids)
            scale = 1.0 / math.sqrt(max_count) if max_count > 1 else 1.0
        else:
            scale = 1.0
        compressed = weight * scale
        compressed_seed_weights[movie_id] = compressed
        for actor_id in actor_ids:
            seed_actress_weights[actor_id] += compressed

    subscribed_actor_ids = load_subscribed_actor_ids()
    frequent_actress_ids = {
        actor_id for actor_id, count in actress_seed_counts.items() if count >= 2
    }
    priority_seed_actresses = {
        actor_id
        for movie_id in (favorite_ids | high_rated_ids)
        for actor_id in seed_movie_actresses.get(movie_id, [])
    }
    known_actress_ids = (
        subscribed_actor_ids | frequent_actress_ids | priority_seed_actresses
    )
    if not known_actress_ids and seed_actress_weights:
        ranked_seed_actresses = sorted(
            seed_actress_weights.items(),
            key=lambda item: (-item[1], item[0]),
        )
        known_actress_ids = {
            actor_id
            for actor_id, _ in ranked_seed_actresses[:KNOWN_ACTRESS_FALLBACK_LIMIT]
        }

    return TasteSignals(
        raw_seed_weights=raw_seed_weights,
        compressed_seed_weights=compressed_seed_weights,
        recent_seed_ids=recent_seed_ids,
        favorite_movie_ids=favorite_ids - low_rated_ids,
        moment_movie_ids=moment_ids - low_rated_ids,
        high_rated_ids=high_rated_ids,
        low_rated_ids=low_rated_ids,
        watched_at_by_movie_id=watched_at_by_movie_id,
        seed_actress_weights=dict(seed_actress_weights),
        seed_movie_actresses=seed_movie_actresses,
        subscribed_actor_ids=subscribed_actor_ids,
        known_actress_ids=known_actress_ids,
    )
